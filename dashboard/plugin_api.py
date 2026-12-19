"""FastAPI routes for hermes-scribe, mounted by Hermes under /api/plugins/hermes-scribe/.

Hermes imports this file standalone (outside the plugin package), so it first locates the
agent-loaded plugin module in ``sys.modules`` (sharing one ``ScribeRuntime``), falling back
to loading the package under a private module name if called before plugin registration.
"""

from __future__ import annotations

import importlib.util
import sys
import threading
from pathlib import Path
from types import ModuleType
from typing import Any, Optional

from fastapi import APIRouter, Body, HTTPException, Query

PLUGIN_DIR = Path(__file__).resolve().parent.parent
PRIVATE_NAME = "_hermes_scribe_backend"

router = APIRouter()
_lock = threading.Lock()
_cached_package: Optional[ModuleType] = None


def _loaded_package() -> Optional[ModuleType]:
    """Find the plugin package already loaded by Hermes in this process, if any."""
    init_file = (PLUGIN_DIR / "__init__.py").resolve()
    for name, module in list(sys.modules.items()):
        if name == PRIVATE_NAME:
            continue
        path = getattr(module, "__file__", None)
        if not isinstance(path, str) or not path.endswith("__init__.py") or "scribe" not in path.lower():
            continue
        try:
            if Path(path).resolve() != init_file:
                continue
        except OSError:
            continue
        if hasattr(module, "ensure_runtime"):
            return module
    return None


def _private_package() -> ModuleType:
    if PRIVATE_NAME in sys.modules:
        return sys.modules[PRIVATE_NAME]
    spec = importlib.util.spec_from_file_location(
        PRIVATE_NAME,
        PLUGIN_DIR / "__init__.py",
        submodule_search_locations=[str(PLUGIN_DIR)],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load hermes-scribe package from {PLUGIN_DIR}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[PRIVATE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(PRIVATE_NAME, None)
        raise
    return module


def _runtime() -> Any:
    global _cached_package
    with _lock:
        if (
            _cached_package is not None
            and _cached_package.__name__ != PRIVATE_NAME
            and sys.modules.get(_cached_package.__name__) is _cached_package
        ):
            return _cached_package.ensure_runtime()
        pkg = _loaded_package() or _private_package()
        _cached_package = pkg
        return pkg.ensure_runtime()


def _budget_error_cls(rt: Any) -> type[Exception]:
    mod = sys.modules.get(rt.store.__class__.__module__)
    return getattr(mod, "PinboardBudgetError", ValueError)


@router.get("/health")
def get_health() -> dict[str, Any]:
    rt = _runtime()
    cfg = rt.get_config()
    lcm_path = cfg.resolved_lcm_db_path(rt.hermes_home)
    return {
        "ok": True,
        "plugin": "hermes-scribe",
        "sync_mode": cfg.sync_mode,
        "pinboard_db": str(rt.store.db_path),
        "lcm_db_available": lcm_path.exists(),
    }


@router.get("/pinboard")
def get_pinboard(
    session_id: str = Query(..., min_length=1),
    category: Optional[str] = Query(None),
    status: str = Query("active"),
    query: Optional[str] = Query(None),
) -> dict[str, Any]:
    rt = _runtime()
    cfg = rt.get_config()
    try:
        snap = rt.store.session_snapshot(
            session_id,
            category=category,
            status=status,
            query=query,
            max_tokens=cfg.max_tokens,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "ok": True,
        "sync_mode": cfg.sync_mode,
        "max_chars": cfg.max_chars,
        **snap,
    }


@router.post("/pinboard/clear-checked")
def post_clear_checked_pins(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    rt = _runtime()
    cfg = rt.get_config()
    session_id = str(body.get("session_id") or "").strip()
    if not session_id:
        raise HTTPException(status_code=400, detail="session_id is required")
    deleted = rt.store.clear_checked(session_id)
    snap = rt.store.session_snapshot(session_id, max_tokens=cfg.max_tokens)
    if deleted > 0:
        rt.notify_pinboard_updated(session_id, snap["version"], "clear_checked")
    return {"ok": True, "deleted": deleted, "pinboard": snap}


@router.post("/pinboard/pin")
def post_pinboard_pin(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    rt = _runtime()
    cfg = rt.get_config()
    session_id = str(body.get("session_id") or "").strip()
    text = str(body.get("text") or "").strip()
    if not session_id:
        raise HTTPException(status_code=400, detail="session_id is required")
    if not text:
        raise HTTPException(status_code=400, detail="text is required")

    category = str(body.get("category") or "note").strip().lower()
    source = str(body.get("source") or "user").strip().lower()
    snippet = str(body.get("snippet") or "").strip()
    source_msg_id = body.get("source_msg_id")
    source_message_uid = body.get("source_message_uid")
    source_node_id = body.get("source_node_id")

    if snippet and (source_msg_id is None and not source_message_uid):
        prov = rt.resolve_snippet(session_id=session_id, snippet=snippet)
        source_msg_id = prov.get("msg_id")
        source_message_uid = prov.get("message_uid")

    budget_cls = _budget_error_cls(rt)
    try:
        item = rt.store.add_pin(
            session_id,
            text,
            category=category,
            source=source,
            source_msg_id=int(source_msg_id) if source_msg_id is not None else None,
            source_message_uid=str(source_message_uid) if source_message_uid else None,
            source_node_id=int(source_node_id) if source_node_id is not None else None,
            max_tokens=cfg.max_tokens,
            max_auto_pins=cfg.max_auto_pins,
        )
    except budget_cls as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    snap = rt.store.session_snapshot(session_id, max_tokens=cfg.max_tokens)
    rt.notify_pinboard_updated(session_id, snap["version"], "pin")
    return {"ok": True, "item": item.to_dict(), "pinboard": snap}


@router.patch("/pinboard/{pin_id}")
def patch_pinboard_pin(pin_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    rt = _runtime()
    cfg = rt.get_config()
    text = body.get("text")
    category = body.get("category")
    if text is None and category is None:
        raise HTTPException(status_code=400, detail="Provide 'text' and/or 'category' to update.")
    budget_cls = _budget_error_cls(rt)
    try:
        item = rt.store.update_pin(
            pin_id,
            text=str(text) if text is not None else None,
            category=str(category) if category is not None else None,
            max_tokens=cfg.max_tokens,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except budget_cls as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    snap = rt.store.session_snapshot(item.session_id, max_tokens=cfg.max_tokens)
    rt.notify_pinboard_updated(item.session_id, snap["version"], "update")
    return {"ok": True, "item": item.to_dict(), "pinboard": snap}


@router.post("/pinboard/{pin_id}/check")
def post_check_pinboard_pin(pin_id: str, body: Optional[dict[str, Any]] = Body(default=None)) -> dict[str, Any]:
    rt = _runtime()
    cfg = rt.get_config()
    payload = body if isinstance(body, dict) else {}
    reason = payload.get("reason")
    actor = str(payload.get("actor") or "user").strip().lower()
    try:
        item = rt.store.check_pin(
            pin_id,
            actor="agent" if actor == "agent" else "user",
            reason=str(reason) if reason is not None else None,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    snap = rt.store.session_snapshot(item.session_id, max_tokens=cfg.max_tokens)
    rt.notify_pinboard_updated(item.session_id, snap["version"], "check")
    return {"ok": True, "item": item.to_dict(), "pinboard": snap}


@router.post("/pinboard/{pin_id}/uncheck")
def post_uncheck_pinboard_pin(pin_id: str) -> dict[str, Any]:
    rt = _runtime()
    cfg = rt.get_config()
    budget_cls = _budget_error_cls(rt)
    try:
        item = rt.store.uncheck_pin(pin_id, actor="user", max_tokens=cfg.max_tokens)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except budget_cls as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    snap = rt.store.session_snapshot(item.session_id, max_tokens=cfg.max_tokens)
    rt.notify_pinboard_updated(item.session_id, snap["version"], "uncheck")
    return {"ok": True, "item": item.to_dict(), "pinboard": snap}


@router.delete("/pinboard/{pin_id}")
def delete_pinboard_pin(pin_id: str) -> dict[str, Any]:
    rt = _runtime()
    cfg = rt.get_config()
    try:
        item = rt.store.unpin(pin_id, actor="user", confirm_user_pin=True)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    snap = rt.store.session_snapshot(item.session_id, max_tokens=cfg.max_tokens)
    rt.notify_pinboard_updated(item.session_id, snap["version"], "unpin")
    return {"ok": True, "pin_id": item.pin_id, "pinboard": snap}


@router.get("/pinboard/{pin_id}/source")
def get_pinboard_pin_source(
    pin_id: str,
    window: int = Query(2, ge=0, le=10),
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    rt = _runtime()
    try:
        data = rt.lookup_pin_source(pin_id, window=window, limit=limit, offset=offset)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True, **data}


@router.get("/notes")
def get_session_notes(
    session_id: str = Query(..., min_length=1),
    depth: Optional[int] = Query(None, ge=0),
) -> dict[str, Any]:
    rt = _runtime()
    data = rt.lcm_reader().list_session_notes(session_id, depth=depth)
    return {"ok": True, **data}


@router.get("/notes/{node_id}/turns")
def get_note_source_turns(
    node_id: int,
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    rt = _runtime()
    data = rt.lcm_reader().get_node_source_turns(node_id, limit=limit, offset=offset)
    if data.get("error") == "node_not_found":
        raise HTTPException(status_code=404, detail=f"Summary node {node_id} not found")
    return {"ok": True, **data}


@router.get("/metrics")
def get_metrics(
    session_id: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
) -> dict[str, Any]:
    rt = _runtime()
    cfg = rt.get_config()
    summary = rt.store.get_metrics_summary(session_id=session_id, limit=limit)
    return {"ok": True, "active_sync_mode": cfg.sync_mode, **summary}


@router.get("/telemetry")
def get_telemetry(session_id: str = Query(..., min_length=1)) -> dict[str, Any]:
    rt = _runtime()
    data = rt.get_session_telemetry(session_id)
    return {"ok": True, **data}


@router.get("/config")
def get_config() -> dict[str, Any]:
    rt = _runtime()
    return {"ok": True, "config": rt.get_config().to_dict()}


@router.post("/config/sync-mode")
def post_sync_mode(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    rt = _runtime()
    mode = str(body.get("sync_mode") or "").strip()
    try:
        cfg = rt.set_sync_mode(mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "sync_mode": cfg.sync_mode, "config": cfg.to_dict()}
