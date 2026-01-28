from __future__ import annotations

import os, json, time, uuid
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Depends, HTTPException, Header, UploadFile, File as UpFile, Request, Form
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.orm import Session
from sqlalchemy import select, func, text

from prometheus_client import generate_latest, CONTENT_TYPE_LATEST
from fastapi.responses import Response

from .db import get_db, ENGINE
from .models import User, Thread, Message, File, FileText, FileChunk, AuditLog, Agent, AgentKnowledge, AgentLink
from .security import require_secret, new_salt, pbkdf2_hash, verify_password, mint_token, decode_token
from .extractors import extract_text
from .retrieval import keyword_retrieve

# Optional OpenAI
try:
    from openai import OpenAI
except Exception:
    OpenAI = None  # type: ignore

APP_VERSION = "2.0.3"
RAG_MODE = "keyword"

def new_id() -> str:
    return uuid.uuid4().hex

def now_ts() -> int:
    return int(time.time())

def cors_list() -> List[str]:
    raw = os.getenv("CORS_ORIGINS", "").strip()
    if not raw:
        return ["*"]
    return [x.strip() for x in raw.split(",") if x.strip()]

def tenant_mode() -> str:
    return os.getenv("TENANT_MODE", "multi")

def default_tenant() -> str:
    return os.getenv("DEFAULT_TENANT", "public")

def admin_api_key() -> str:
    return os.getenv("ADMIN_API_KEY", "").strip()

def admin_emails() -> List[str]:
    raw = os.getenv("ADMIN_EMAILS", "").strip()
    if not raw:
        return []
    return [x.strip().lower() for x in raw.split(",") if x.strip()]

def enable_streaming() -> bool:
    return os.getenv("ENABLE_STREAMING", "0").strip() in ("1", "true", "True")

def get_linked_agents(db: Session, org: str, source_agent_id: str) -> Dict[str, List[str]]:
    """Return linked agents grouped by mode: consult, delegate."""
    rows = db.execute(
        select(AgentLink.target_agent_id, AgentLink.mode).where(
            AgentLink.org_slug == org,
            AgentLink.source_agent_id == source_agent_id,
            AgentLink.enabled == True,
        ).order_by(AgentLink.created_at.desc())
    ).all()
    consult: List[str] = []
    delegate: List[str] = []
    for r in rows:
        if not r or not r[0]:
            continue
        tid = r[0]
        mode = (r[1] or "consult").strip().lower()
        if mode == "delegate":
            delegate.append(tid)
        else:
            consult.append(tid)
    # de-dup keep order
    consult = list(dict.fromkeys(consult))
    delegate = list(dict.fromkeys(delegate))
    return {"consult": consult, "delegate": delegate}

def get_agent_file_ids(db: Session, org: str, agent_ids: List[str]) -> List[str]:
    if not agent_ids:
        return []
    rows = db.execute(
        select(AgentKnowledge.file_id).where(
            AgentKnowledge.org_slug == org,
            AgentKnowledge.enabled == True,
            AgentKnowledge.agent_id.in_(agent_ids),
        )
    ).all()
    return [r[0] for r in rows if r and r[0]]

def rag_fallback_recent_chunks(db: Session, org: str, file_ids: List[str], top_k: int = 6) -> List[Dict[str, Any]]:
    """Fallback: when keyword retrieval yields nothing, use chunks from the most recent file."""
    if not file_ids:
        return []
    # pick most recent file by created_at
    row = db.execute(
        select(File.id).where(File.org_slug == org, File.id.in_(file_ids)).order_by(File.created_at.desc()).limit(1)
    ).first()
    if not row or not row[0]:
        return []
    fid = row[0]
    chunks = db.execute(
        select(FileChunk).where(FileChunk.org_slug == org, FileChunk.file_id == fid).order_by(FileChunk.idx.asc()).limit(top_k)
    ).scalars().all()
    if not chunks:
        return []
    f = db.get(File, fid)
    filename = f.filename if f else fid
    out: List[Dict[str, Any]] = []
    for c in chunks:
        out.append({"file_id": fid, "filename": filename, "content": c.content, "score": 0.0, "idx": getattr(c, "idx", None), "fallback": True})
    return out



# --- Railway / Edge hardening: always answer CORS preflight ---
# Some proxies may return 502 if OPTIONS is not answered quickly.
# CORSMiddleware should handle it, but this catch-all guarantees a fast 204.
from fastapi import Response as _Resp

@app.options('/{path:path}')
async def _preflight(path: str):
    return _Resp(status_code=204)


@app.middleware("http")
async def request_id_mw(request: Request, call_next):
    rid = request.headers.get("x-request-id") or new_id()
    start = time.time()
    try:
        resp = await call_next(request)
    finally:
        pass
    resp.headers["x-request-id"] = rid
    resp.headers["x-orkio-version"] = APP_VERSION
    return resp

@app.on_event("startup")
def _startup():
    # Hard safety gate: JWT secret must exist.
    require_secret()

    # DB is optional for smoke tests, but if configured we ensure tables exist.
    if ENGINE is not None:
        try:
            from .db import Base  # type: ignore
            Base.metadata.create_all(bind=ENGINE)
        except Exception:
            # Never crash startup for auto-create issues; health endpoint will reveal DB status.
            pass

    # ADMIN_API_KEY is optional. If not set, admin access is granted only via admin-role JWT.
    # (ADMIN_EMAILS controls who becomes admin on register/login.)
    return None


@app.get("/")
def root():
    # Railway default healthcheck may hit "/"
    return {"status": "ok", "service": "orkio-api", "version": APP_VERSION}

@app.get("/health")
def health_root():
    return {"status": "ok", "service": "orkio-api", "version": APP_VERSION}

@app.get("/api/health")
def health():
    return {"status": "ok", "db": "ok" if db_ok() else "down", "version": APP_VERSION, "rag": RAG_MODE}

@app.get("/api/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

@app.post("/api/auth/register", response_model=TokenOut)
def register(inp: RegisterIn, db: Session = Depends(get_db)):
    org = (inp.tenant or default_tenant()).strip()
    email = inp.email.lower().strip()
    # auto-admin
    role = "admin" if email in admin_emails() else "user"

    existing = db.execute(select(User).where(User.org_slug == org, User.email == email)).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="Email already registered")

    salt = new_salt()
    pw_hash = pbkdf2_hash(inp.password, salt)
    u = User(id=new_id(), org_slug=org, email=email, name=inp.name.strip(), role=role, salt=salt, pw_hash=pw_hash, created_at=now_ts())
    db.add(u)
    db.commit()

    token = mint_token({"sub": u.id, "org": org, "email": u.email, "name": u.name, "role": u.role})
    return {"access_token": token, "token_type": "bearer", "user": {"id": u.id, "email": u.email, "name": u.name, "role": u.role}}

@app.post("/api/auth/login", response_model=TokenOut)
def login(inp: LoginIn, db: Session = Depends(get_db)):
    org = (inp.tenant or default_tenant()).strip()
    email = inp.email.lower().strip()
    u = db.execute(select(User).where(User.org_slug == org, User.email == email)).scalar_one_or_none()
    if not u or not verify_password(inp.password, u.salt, u.pw_hash):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    token = mint_token({"sub": u.id, "org": org, "email": u.email, "name": u.name, "role": u.role})
    return {"access_token": token, "token_type": "bearer", "user": {"id": u.id, "email": u.email, "name": u.name, "role": u.role}}

@app.get("/api/threads")
def list_threads(x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    rows = db.execute(select(Thread).where(Thread.org_slug == org).order_by(Thread.created_at.desc())).scalars().all()
    return [{"id": t.id, "title": t.title, "created_at": t.created_at} for t in rows]

@app.post("/api/threads")
def create_thread(inp: ThreadIn, x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    t = Thread(id=new_id(), org_slug=org, title=inp.title, created_at=now_ts())
    db.add(t)
    db.commit()
    return {"id": t.id, "title": t.title, "created_at": t.created_at}

@app.get("/api/messages")
def list_messages(thread_id: str, x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    rows = db.execute(select(Message).where(Message.org_slug == org, Message.thread_id == thread_id).order_by(Message.created_at.asc())).scalars().all()
    return [{"id": m.id, "role": m.role, "content": m.content, "created_at": m.created_at} for m in rows]

def _openai_answer(message: str, context_chunks: List[Dict[str, Any]], system_prompt: Optional[str] = None, model_override: Optional[str] = None, temperature: Optional[float] = None) -> Optional[str]:
    key = os.getenv("OPENAI_API_KEY", "").strip()
    model = (model_override or os.getenv("OPENAI_MODEL", "gpt-4o-mini")).strip()
    if not key or OpenAI is None:
        return None
    client = OpenAI(api_key=key)
    ctx = ""
    for c in context_chunks[:6]:
        fn = c.get("filename") or c.get("file_id")
        ctx += f"\n\n[Arquivo: {fn}]\n{c.get('content','')}"
    system = system_prompt or "Você é o Orkio. Responda de forma objetiva. Use o contexto de documentos quando disponível."
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": f"Contexto:\n{ctx}\n\nPergunta: {message}"},
    ]
    try:
        kwargs = {"model": model, "messages": messages}
        if temperature is not None:
            kwargs["temperature"] = temperature
        r = client.chat.completions.create(**kwargs)
        return (r.choices[0].message.content or "").strip()
    except Exception:
        return None

@app.post("/api/chat", response_model=ChatOut)
def chat(inp: ChatIn, x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)

    # Resolve agent (use provided, or fallback to default)
    agent = None
    agent_file_ids: List[str] | None = None
    if inp.agent_id:
        agent = db.execute(select(Agent).where(Agent.org_slug == org, Agent.id == inp.agent_id)).scalar_one_or_none()
        if not agent:
            raise HTTPException(status_code=404, detail="Agent not found")
    else:
        # Try to find default agent for this org
        agent = db.execute(select(Agent).where(Agent.org_slug == org, Agent.is_default == True)).scalar_one_or_none()
    
    # If agent found, get scoped knowledge (agent + linked agents)
    if agent:
        linked = get_linked_agents(db, org, agent.id)
        scope_agent_ids = [agent.id] + (linked.get('consult') or [])
        agent_file_ids = get_agent_file_ids(db, org, scope_agent_ids)
    # Ensure thread
    tid = inp.thread_id
    if not tid:
        t = Thread(id=new_id(), org_slug=org, title="Nova conversa", created_at=now_ts())
        db.add(t)
        db.commit()
        tid = t.id

    # Save user message
    m_user = Message(id=new_id(), org_slug=org, thread_id=tid, role="user", content=inp.message, created_at=now_ts())
    db.add(m_user)
    db.commit()

    # Determine top_k: use agent's rag_top_k if available, else input's top_k
    effective_top_k = agent.rag_top_k if agent and agent.rag_enabled else inp.top_k
    
    # Retrieve context (keyword fallback) - only if RAG is enabled for agent
    citations = []
    if not agent or agent.rag_enabled:
        citations = keyword_retrieve(db, org_slug=org, query=inp.message, top_k=effective_top_k, file_ids=agent_file_ids)

    # Determine temperature
    temperature = None
    if agent and agent.temperature:
        try:
            temperature = float(agent.temperature)
        except:
            pass

    # Answer
    answer = _openai_answer(inp.message, citations, system_prompt=(agent.system_prompt if agent else None), model_override=(agent.model if agent else None), temperature=temperature)
    if not answer:
        if citations:
            snippet = (citations[0].get("content") or "")[:600]
            fn = citations[0].get("filename") or citations[0].get("file_id")
            answer = f"Encontrei esta informação no documento ({fn}):\n\n{snippet}"
        else:
            answer = "Ainda não encontrei informação nos documentos enviados para responder com precisão. Você pode anexar um documento relacionado?"
    # Save assistant message
    m_ass = Message(id=new_id(), org_slug=org, thread_id=tid, role="assistant", content=answer, created_at=now_ts())
    db.add(m_ass)
    db.commit()

    return {"thread_id": tid, "answer": answer, "citations": citations}


@app.post("/api/agents/delegate")
def agent_delegate(inp: DelegateIn, x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    """Send a one-way instruction from the current (source) agent context to a target agent. Requires an enabled AgentLink with mode=delegate."""
    org = get_org(x_org_slug)
    source_agent_id = None
    # Source agent must be provided via header for safety
    # UI can send X-Agent-Id when delegating from within an agent context.
    # If missing, deny to avoid implicit cross-agent behavior.
    raise_if_missing = True
    # FastAPI normalizes header name
    # We'll read raw header via Request is not present here, so rely on explicit field in instruction later if needed.
    # For now: require source agent in instruction as prefix not safe; instead enforce via custom header in future.
    # Minimal: use DEFAULT agent as source if present.
    src = db.execute(select(Agent).where(Agent.org_slug == org, Agent.is_default == True)).scalar_one_or_none()
    if src:
        source_agent_id = src.id
        raise_if_missing = False
    if raise_if_missing:
        raise HTTPException(status_code=400, detail="Source agent context missing")

    target_agent_id = inp.target_agent_id
    # Validate target agent exists
    tgt = db.execute(select(Agent).where(Agent.org_slug == org, Agent.id == target_agent_id)).scalar_one_or_none()
    if not tgt:
        raise HTTPException(status_code=404, detail="Target agent not found")

    # Validate delegate link exists and enabled
    link = db.execute(
        select(AgentLink).where(
            AgentLink.org_slug == org,
            AgentLink.source_agent_id == source_agent_id,
            AgentLink.target_agent_id == target_agent_id,
            AgentLink.enabled == True,
            AgentLink.mode == "delegate",
        )
    ).scalar_one_or_none()
    if not link:
        raise HTTPException(status_code=403, detail="No delegate link from source to target")

    # Create a thread for the target (or reuse none: always create for safety)
    tid = None
    if inp.create_thread:
        title = (inp.thread_title or f"Instrução de agente ({source_agent_id})").strip()
        t = Thread(id=new_id(), org_slug=org, title=title[:200], created_at=now_ts())
        db.add(t); db.commit()
        tid = t.id

    # Store as system+user messages for traceability
    sys_msg = Message(id=new_id(), org_slug=org, thread_id=tid, role="system", content=f"[delegate] source_agent_id={source_agent_id}", created_at=now_ts())
    usr_msg = Message(id=new_id(), org_slug=org, thread_id=tid, role="user", content=inp.instruction, created_at=now_ts())
    db.add(sys_msg); db.add(usr_msg); db.commit()

    # Run the target agent to generate an acknowledgement/plan (non-recursive, no further delegations here)
    agent_file_ids = get_agent_file_ids(db, org, [target_agent_id])
    citations = keyword_retrieve(db, org_slug=org, query=inp.instruction, top_k=tgt.rag_top_k if tgt and tgt.rag_enabled else 6, file_ids=agent_file_ids) if (tgt and tgt.rag_enabled) else []
    answer = _openai_answer(inp.instruction, citations, system_prompt=tgt.system_prompt, model_override=tgt.model, temperature=float(tgt.temperature) if tgt.temperature else None) or "Recebido. Vou seguir as orientações."
    m_ass = Message(id=new_id(), org_slug=org, thread_id=tid, role="assistant", content=answer, created_at=now_ts())
    db.add(m_ass); db.commit()

    try:
        audit(db, org_slug=org, user_id=user.get("id") if isinstance(user, dict) else None, action="agent_delegate", request_id="delegate", path="/api/agents/delegate", status_code=200, latency_ms=0, meta={"source_agent_id": source_agent_id, "target_agent_id": target_agent_id})
    except Exception:
        pass

    return {"ok": True, "thread_id": tid, "answer": answer}

@app.post("/api/files/upload")
async def upload(file: UploadFile = UpFile(...), agent_id: Optional[str] = Form(None), link_agent: bool = Form(True), x_agent_id: Optional[str] = Header(default=None, alias="X-Agent-Id"), x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    filename = file.filename or "upload"
    raw = await file.read()
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Arquivo muito grande (max 10MB)")

    f = File(id=new_id(), org_slug=org, thread_id=None, filename=filename, mime_type=file.content_type, size_bytes=len(raw), content=raw, extraction_failed=False, created_at=now_ts())
    db.add(f)
    db.commit()

    # Optionally link this upload to an agent (so RAG is scoped correctly)
    resolved_agent_id = agent_id or x_agent_id
    if link_agent and resolved_agent_id:
        try:
            ag = db.get(Agent, resolved_agent_id)
            if ag and ag.org_slug == org:
                existing_link = db.execute(
                    select(AgentKnowledge).where(
                        AgentKnowledge.org_slug == org,
                        AgentKnowledge.agent_id == ag.id,
                        AgentKnowledge.file_id == f.id,
                    )
                ).scalar_one_or_none()
                if not existing_link:
                    db.add(
                        AgentKnowledge(
                            id=new_id(),
                            org_slug=org,
                            agent_id=ag.id,
                            file_id=f.id,
                            enabled=True,
                            created_at=now_ts(),
                        )
                    )
                    db.commit()
        except Exception:
            # Never fail upload due to linking
            pass

    extracted_chars = 0
    text_content = ""
    try:
        text_content, extracted_chars = extract_text(filename, raw)
        ft = FileText(id=new_id(), org_slug=org, file_id=f.id, text=text_content, extracted_chars=extracted_chars, created_at=now_ts())
        db.add(ft)

        # Chunking (deterministic)
        chunk_chars = int(os.getenv("RAG_CHUNK_CHARS", "1200"))
        overlap = int(os.getenv("RAG_CHUNK_OVERLAP", "200"))
        text_len = len(text_content)
        idx = 0
        pos = 0
        while pos < text_len:
            end = min(text_len, pos + chunk_chars)
            chunk = text_content[pos:end].strip()
            if chunk:
                db.add(FileChunk(id=new_id(), org_slug=org, file_id=f.id, idx=idx, content=chunk, created_at=now_ts()))
                idx += 1
            if end >= text_len:
                break
            pos = max(0, end - overlap)

        db.commit()
    except Exception:
        f.extraction_failed = True
        db.add(f)
        db.commit()

    return {"file_id": f.id, "filename": f.filename, "status": "stored", "extracted_chars": extracted_chars}

@app.get("/api/files")
def list_files(x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    rows = db.execute(select(File).where(File.org_slug == org).order_by(File.created_at.desc())).scalars().all()
    return [{"id": f.id, "filename": f.filename, "size_bytes": f.size_bytes, "extraction_failed": f.extraction_failed, "created_at": f.created_at} for f in rows]

# --- Admin ---
@app.get("/api/admin/overview")
def admin_overview(_admin=Depends(require_admin_access), db: Session = Depends(get_db)):
    return {
        "tenants": db.execute(select(func.count(func.distinct(User.org_slug)))).scalar_one(),
        "users": db.execute(select(func.count(User.id))).scalar_one(),
        "threads": db.execute(select(func.count(Thread.id))).scalar_one(),
        "messages": db.execute(select(func.count(Message.id))).scalar_one(),
        "files": db.execute(select(func.count(File.id))).scalar_one(),
    }

@app.get("/api/admin/users")
def admin_users(_admin=Depends(require_admin_access), db: Session = Depends(get_db)):
    rows = db.execute(select(User).order_by(User.created_at.desc()).limit(200)).scalars().all()
    return [{"id": u.id, "org_slug": u.org_slug, "email": u.email, "name": u.name, "role": u.role, "created_at": u.created_at} for u in rows]

@app.get("/api/admin/files")
def admin_files(institutional_only: bool = False, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    q = select(File).where(File.org_slug == org)
    if institutional_only:
        q = q.where(File.is_institutional == True)
    rows = db.execute(q.order_by(File.created_at.desc()).limit(200)).scalars().all()
    return [{"id": f.id, "org_slug": f.org_slug, "filename": f.filename, "size_bytes": f.size_bytes, "extraction_failed": f.extraction_failed, "is_institutional": getattr(f, "is_institutional", False), "created_at": f.created_at} for f in rows]


@app.post("/api/admin/files/upload")
async def admin_upload_file(file: UploadFile = UpFile(...), x_org_slug: Optional[str] = Header(default=None), _admin=Depends(require_admin_access), db: Session = Depends(get_db)):
    """
    Upload institutional document (global) that can be linked to multiple agents.
    It is NOT auto-linked to any agent.
    """
    org = get_org(x_org_slug)
    filename = file.filename or "upload"
    raw = await file.read()
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Arquivo muito grande (max 10MB)")

    f = File(
        id=new_id(),
        org_slug=org,
        thread_id=None,
        filename=filename,
        mime_type=file.content_type,
        size_bytes=len(raw),
        content=raw,
        extraction_failed=False,
        is_institutional=True,
        created_at=now_ts(),
    )
    db.add(f)
    db.commit()

    extracted_chars = 0
    text_content = ""
    try:
        text_content, extracted_chars = extract_text(filename, raw)
        ft = FileText(id=new_id(), org_slug=org, file_id=f.id, text=text_content, extracted_chars=extracted_chars, created_at=now_ts())
        db.add(ft)

        # Chunking (deterministic)
        chunk_chars = int(os.getenv("RAG_CHUNK_CHARS", "1200"))
        overlap = int(os.getenv("RAG_CHUNK_OVERLAP", "200"))
        text_len = len(text_content)
        idx = 0
        pos = 0
        while pos < text_len:
            end = min(text_len, pos + chunk_chars)
            chunk = text_content[pos:end].strip()
            if chunk:
                db.add(FileChunk(id=new_id(), org_slug=org, file_id=f.id, idx=idx, content=chunk, created_at=now_ts()))
                idx += 1
            if end >= text_len:
                break
            pos = max(0, end - overlap)

        db.commit()
    except Exception:
        f.extraction_failed = True
        db.add(f)
        db.commit()

    # audit
    try:
        audit(db, org_slug=org, user_id=None, action="admin_file_upload", request_id="admin", path="/api/admin/files/upload", status_code=200, latency_ms=0, meta={"file_id": f.id, "filename": f.filename, "is_institutional": True})
    except Exception:
        pass

    return {"file_id": f.id, "filename": f.filename, "status": "stored", "is_institutional": True, "extracted_chars": extracted_chars}

@app.get("/api/admin/audit")
def admin_audit(_admin=Depends(require_admin_access), db: Session = Depends(get_db)):
    rows = db.execute(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(200)).scalars().all()
    out = []
    for a in rows:
        try:
            meta = json.loads(a.meta) if a.meta else {}
        except Exception:
            meta = {}
        out.append(
            {
                "id": a.id,
                "org_slug": a.org_slug,
                "user_id": a.user_id,
                "action": a.action,
                "meta": meta,
                "request_id": a.request_id,
                "path": a.path,
                "status_code": a.status_code,
                "latency_ms": a.latency_ms,
                "created_at": a.created_at,
            }
        )
    return out


class AgentIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: Optional[str] = Field(default=None, max_length=400)
    system_prompt: str = Field(default="", max_length=20000)
    model: Optional[str] = Field(default=None, max_length=80)
    embedding_model: Optional[str] = Field(default=None, max_length=80)
    temperature: Optional[float] = Field(default=None, ge=0, le=2)
    rag_enabled: bool = True
    rag_top_k: int = Field(default=6, ge=1, le=20)
    is_default: bool = False

class AgentLinkIn(BaseModel):
    file_id: str
    enabled: bool = True

class AgentToAgentLinkIn(BaseModel):
    target_agent_ids: List[str] = Field(default_factory=list)
    mode: str = Field(default="consult")  # consult|delegate


@app.get("/api/agents")
def list_agents(x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    rows = db.execute(select(Agent).where(Agent.org_slug == org).order_by(Agent.updated_at.desc())).scalars().all()
    return [{"id": a.id, "name": a.name, "description": a.description, "rag_enabled": a.rag_enabled, "rag_top_k": a.rag_top_k, "model": a.model, "temperature": a.temperature, "is_default": a.is_default, "updated_at": a.updated_at} for a in rows]



@app.get("/api/admin/agents/{agent_id}/links")
def admin_get_agent_links(agent_id: str, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    rows = db.execute(
        select(AgentLink).where(
            AgentLink.org_slug == org,
            AgentLink.source_agent_id == agent_id,
            AgentLink.enabled == True,
        ).order_by(AgentLink.created_at.desc())
    ).scalars().all()
    return [{"id": r.id, "source_agent_id": r.source_agent_id, "target_agent_id": r.target_agent_id, "mode": r.mode, "enabled": r.enabled, "created_at": r.created_at} for r in rows]

@app.put("/api/admin/agents/{agent_id}/links")
def admin_put_agent_links(agent_id: str, inp: AgentToAgentLinkIn, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    # ensure agent exists
    src = db.execute(select(Agent).where(Agent.org_slug == org, Agent.id == agent_id)).scalar_one_or_none()
    if not src:
        raise HTTPException(status_code=404, detail="Agent not found")

    # disable existing links
    existing = db.execute(select(AgentLink).where(AgentLink.org_slug == org, AgentLink.source_agent_id == agent_id)).scalars().all()
    for e in existing:
        e.enabled = False
        db.add(e)

    # validate targets (same org)
    targets: List[str] = []
    if inp.target_agent_ids:
        targets = db.execute(select(Agent.id).where(Agent.org_slug == org, Agent.id.in_(inp.target_agent_ids))).scalars().all()

    mode = (inp.mode or "consult").strip() or "consult"
    count = 0
    for tid in targets:
        if tid == agent_id:
            continue
        db.add(AgentLink(id=new_id(), org_slug=org, source_agent_id=agent_id, target_agent_id=tid, mode=mode, enabled=True, created_at=now_ts()))
        count += 1

    db.commit()
    return {"ok": True, "count": count}

@app.get("/api/admin/agents")
def admin_agents(_admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    # Admin can list per-org (from header) or all if header omitted in single-tenant mode
    org = get_org(x_org_slug)
    rows = db.execute(select(Agent).where(Agent.org_slug == org).order_by(Agent.updated_at.desc()).limit(200)).scalars().all()
    return [{"id": a.id, "org_slug": a.org_slug, "name": a.name, "description": a.description, "system_prompt": a.system_prompt, "rag_enabled": a.rag_enabled, "rag_top_k": a.rag_top_k, "model": a.model, "embedding_model": a.embedding_model, "temperature": a.temperature, "is_default": a.is_default, "created_at": a.created_at, "updated_at": a.updated_at} for a in rows]

@app.post("/api/admin/agents")
def admin_create_agent(inp: AgentIn, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    now = now_ts()
    # If setting as default, unset other defaults first
    if inp.is_default:
        db.execute(text("UPDATE agents SET is_default=0 WHERE org_slug=:org"), {"org": org})
    a = Agent(
        id=new_id(),
        org_slug=org,
        name=inp.name.strip(),
        description=inp.description,
        system_prompt=inp.system_prompt,
        model=inp.model,
        embedding_model=inp.embedding_model,
        temperature=str(inp.temperature) if inp.temperature is not None else None,
        rag_enabled=bool(inp.rag_enabled),
        rag_top_k=inp.rag_top_k,
        is_default=bool(inp.is_default),
        created_at=now,
        updated_at=now,
    )
    db.add(a)
    db.commit()
    return {"id": a.id}

@app.put("/api/admin/agents/{agent_id}")
def admin_update_agent(agent_id: str, inp: AgentIn, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    a = db.execute(select(Agent).where(Agent.org_slug == org, Agent.id == agent_id)).scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Agent not found")
    # If setting as default, unset other defaults first
    if inp.is_default and not a.is_default:
        db.execute(text("UPDATE agents SET is_default=0 WHERE org_slug=:org"), {"org": org})
    a.name = inp.name.strip()
    a.description = inp.description
    a.system_prompt = inp.system_prompt
    a.model = inp.model
    a.embedding_model = inp.embedding_model
    a.temperature = str(inp.temperature) if inp.temperature is not None else None
    a.rag_enabled = bool(inp.rag_enabled)
    a.rag_top_k = inp.rag_top_k
    a.is_default = bool(inp.is_default)
    a.updated_at = now_ts()
    db.add(a)
    db.commit()
    return {"ok": True}

@app.delete("/api/admin/agents/{agent_id}")
def admin_delete_agent(agent_id: str, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    a = db.execute(select(Agent).where(Agent.org_slug == org, Agent.id == agent_id)).scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Agent not found")
    db.execute(text("DELETE FROM agent_knowledge WHERE org_slug=:org AND agent_id=:aid"), {"org": org, "aid": agent_id})
    db.delete(a)
    db.commit()
    return {"ok": True}

@app.get("/api/admin/agents/{agent_id}/knowledge")
def admin_agent_knowledge(agent_id: str, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    rows = db.execute(select(AgentKnowledge).where(AgentKnowledge.org_slug == org, AgentKnowledge.agent_id == agent_id).order_by(AgentKnowledge.created_at.desc())).scalars().all()
    return [{"id": r.id, "file_id": r.file_id, "enabled": r.enabled, "created_at": r.created_at} for r in rows]

@app.post("/api/admin/agents/{agent_id}/knowledge")
def admin_add_agent_knowledge(agent_id: str, inp: AgentLinkIn, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    # ensure agent exists
    a = db.execute(select(Agent).where(Agent.org_slug == org, Agent.id == agent_id)).scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Agent not found")
    # upsert
    existing = db.execute(select(AgentKnowledge).where(AgentKnowledge.org_slug == org, AgentKnowledge.agent_id == agent_id, AgentKnowledge.file_id == inp.file_id)).scalar_one_or_none()
    if existing:
        existing.enabled = bool(inp.enabled)
        db.add(existing)
        db.commit()
        return {"id": existing.id}
    r = AgentKnowledge(id=new_id(), org_slug=org, agent_id=agent_id, file_id=inp.file_id, enabled=bool(inp.enabled), created_at=now_ts())
    db.add(r)
    db.commit()
    return {"id": r.id}

@app.delete("/api/admin/agents/{agent_id}/knowledge/{link_id}")
def admin_remove_agent_knowledge(agent_id: str, link_id: str, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    r = db.execute(select(AgentKnowledge).where(AgentKnowledge.org_slug == org, AgentKnowledge.agent_id == agent_id, AgentKnowledge.id == link_id)).scalar_one_or_none()
    if not r:
        raise HTTPException(status_code=404, detail="Link not found")
    db.delete(r)
    db.commit()
    return {"ok": True}
