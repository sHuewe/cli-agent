"""API-backed browser asset, lease, session and command handlers."""
from __future__ import annotations
from typing import Any
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from cli_agent.interfaces.agent_api_sessions import MAX_PROMPT_BYTES


def build_browser_handlers(service: Any, ui: dict[str, Any], error: Any, checked_json: Any) -> dict[str, Any]:
    def browser_security_headers(response: Response) -> Response:
        from cli_agent.interfaces.web_ui import _security_headers
        response = _security_headers(response)
        # The API-backed browser makes same-origin fetch requests only.
        response.headers["Content-Security-Policy"] = (
            response.headers["Content-Security-Policy"].replace(" ws://127.0.0.1:*", "")
        )
        return response

    # Render once before serving requests. Managed startup supplies the
    # checked snapshot; direct host callers are also rendered once here.
    rendered_ui = ui.get("rendered_ui")
    if rendered_ui is None:
        from cli_agent.interfaces.web_ui import render_index_html
        rendered_ui = render_index_html(ui.get("ui_config"), project_template=ui.get("ui_template"))

    async def ui_index(_request: Request) -> Response:
        return browser_security_headers(HTMLResponse(rendered_ui))

    async def ui_css(_request: Request) -> Response:
        from cli_agent.interfaces.web_ui import APP_CSS
        return browser_security_headers(PlainTextResponse(APP_CSS, media_type="text/css"))

    async def ui_theme_css(request: Request) -> Response:
        from importlib.resources import files
        theme = request.path_params["theme"]
        if theme not in {"bright", "dark"}:
            return browser_security_headers(PlainTextResponse("Not found", status_code=404))
        resource = files("cli_agent.interfaces").joinpath("static", "themes", theme + ".css")
        return browser_security_headers(PlainTextResponse(
            resource.read_text(encoding="utf-8"), media_type="text/css",
        ))

    async def ui_project_css(request: Request) -> Response:
        name = request.path_params["name"] + ".css"
        data = ui.get("ui_stylesheets", {}).get(name)
        if data is None:
            return browser_security_headers(PlainTextResponse("Not found", status_code=404))
        return browser_security_headers(PlainTextResponse(data, media_type="text/css"))

    async def ui_favicon_svg(_request: Request) -> Response:
        """Serve the CSS-equivalent default logo or the configured symbol as SVG."""
        from importlib.resources import files
        from html import escape

        icon = getattr(ui.get("ui_config"), "icon", None)
        symbol = bool(icon and not icon.startswith("ui/"))
        filename = "favicon-symbol.svg" if symbol else "favicon-default.svg"
        svg = files("cli_agent.interfaces").joinpath(
            "static", filename,
        ).read_text(encoding="utf-8")
        if symbol:
            svg = svg.replace("__CLI_AGENT_SYMBOL__", escape(icon, quote=False))
        response = browser_security_headers(Response(svg, media_type="image/svg+xml"))
        # The SVG is self-contained: no script, styles, network or navigation.
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'none'; style-src 'none'; sandbox"
        )
        return response

    async def ui_icon_image(request: Request) -> Response:
        # Serve only the exact image read from private project configuration
        # at startup. Unknown filenames are never resolved from disk.
        asset = ui.get("ui_icon_asset")
        if asset is None or request.path_params["filename"] != asset[0]:
            return browser_security_headers(PlainTextResponse("Not found", status_code=404))
        return browser_security_headers(Response(asset[1], media_type=asset[2]))

    async def ui_js(_request: Request) -> Response:
        from cli_agent.interfaces.web_ui_api import API_APP_JS
        return browser_security_headers(PlainTextResponse(API_APP_JS, media_type="application/javascript"))

    async def ui_i18n(_request: Request) -> Response:
        from cli_agent.interfaces.web_ui_api import API_I18N_JS
        return browser_security_headers(PlainTextResponse(API_I18N_JS, media_type="application/javascript"))

    async def ui_locales(_request: Request) -> Response:
        from cli_agent.interfaces.web_ui_locales import available_locales
        return browser_security_headers(JSONResponse(available_locales()))

    async def ui_locale(request: Request) -> Response:
        from cli_agent.interfaces.web_ui_locales import get_locale
        catalog = get_locale(request.path_params["locale"])
        if catalog is None:
            return browser_security_headers(JSONResponse({"error": "Unknown locale."}, status_code=404))
        return browser_security_headers(JSONResponse(catalog))

    async def ui_bootstrap(request: Request) -> Response:
        if not (ui is not None):
            raise AssertionError("Runtime invariant failed: ui is not None")
        from cli_agent.interfaces.web_ui_sessions import SessionOccupiedError
        registry = ui["registry"]
        try:
            async with checked_json(request) as body:
                if set(body) - {"session_id", "ticket"}:
                    return error(400, "Unbekannte Session-Parameter.")
                ticket = body.get("ticket")
                if ticket is not None:
                    if not isinstance(ticket, str):
                        return error(400, "Invalid session ticket.")
                    session_id, lease = registry.redeem(ticket)
                else:
                    session_id = body.get("session_id", ui["session_id"])
                    if not isinstance(session_id, str):
                        return error(400, "Invalid session ID.")
                    lease = registry.claim(session_id)
            session = service.sessions[session_id]
            from cli_agent.interfaces.agent_api_sessions import skill_status_snapshot
            return JSONResponse({
                "session_id": session_id, "lease": lease,
                "vision_enabled": bool(getattr(session.agent, "vision_enabled", False)),
                "evidence_enabled": getattr(session.agent, "_evidence_state", None) is not None,
                **ui["info"], **skill_status_snapshot(session.agent),
                "initial_messages": session.initial_messages,
                "history": session.ui_messages,
                "agui_messages": session.agui_messages,
                # UI-only metadata delivered after browser authentication.
                # Independent of the chosen HTML template and AG-UI protocol.
                "tool_display": getattr(ui.get("ui_config"), "tools", {}),
                "pending_interrupt": session._pending_interrupt,
                "active_run": (session._run.id if session._run is not None
                               and not session._run.done else None),
            })
        except SessionOccupiedError as exc:
            return error(409, str(exc))
        except KeyError:
            return error(404, "Session not found.")
        except ValueError as exc:
            return error(400, str(exc))

    async def ui_sessions(_request: Request) -> Response:
        if not (ui is not None):
            raise AssertionError("Runtime invariant failed: ui is not None")
        return JSONResponse({"sessions": ui["registry"].list_sessions()})

    async def ui_session_new(_request: Request) -> Response:
        if not (ui is not None):
            raise AssertionError("Runtime invariant failed: ui is not None")
        from cli_agent.interfaces.web_ui_sessions import SessionOccupiedError
        registry = ui["registry"]
        try:
            session = await service.create()
        except OverflowError:
            return error(429, "Maximale Anzahl von Sessions erreicht.")
        except Exception:
            return error(503, "Session konnte nicht gestartet werden.")
        registry.register(session.id)
        try:
            ticket = registry.invitation(session.id)
        except (SessionOccupiedError, KeyError):
            registry.forget(session.id)
            await service.remove(session.id)
            return error(409, "Session could not be opened.")
        return JSONResponse({"session_id": session.id, "ticket": ticket}, status_code=201)

    async def ui_saved_sessions(_request: Request) -> Response:
        if service.session_storage is None:
            return JSONResponse({"sessions": []})
        try:
            return JSONResponse({"sessions": service.session_storage.list()})
        except (OSError, ValueError):
            return error(500, "Unable to list saved sessions.")

    async def ui_save_session(request: Request) -> Response:
        if service.session_storage is None:
            return error(503, "Saved sessions are not configured.")
        registry = ui["registry"]
        try:
            async with checked_json(request) as body:
                if (set(body) - {"session_id", "name", "snapshot_id"}
                        or not isinstance(body.get("session_id"), str)
                        or not isinstance(body.get("name"), str)):
                    return error(400, "Invalid save request.")
                sid = body["session_id"]
                if not registry.is_owner(sid, request.headers.get("x-cli-agent-lease")):
                    return error(403, "No valid tab lease.")
                snapshot_id = body.get("snapshot_id")
                if snapshot_id is not None and not isinstance(snapshot_id, str):
                    return error(400, "Invalid saved session ID.")
                target = service.sessions[sid]
                result = service.session_storage.save(
                    target, body["name"], snapshot_id=snapshot_id or getattr(target, "saved_snapshot_id", None))
                target.saved_snapshot_id = result["id"]
            return JSONResponse(result, status_code=201)
        except KeyError:
            return error(404, "Session not found.")
        except (ValueError, OSError) as exc:
            return error(400, str(exc))
        except RuntimeError as exc:
            return error(409, str(exc))

    async def ui_load_saved_session(request: Request) -> Response:
        if service.session_storage is None:
            return error(503, "Saved sessions are not configured.")
        registry = ui["registry"]
        try:
            session = await service.restore_saved_session(request.path_params["snapshot_id"])
        except FileNotFoundError:
            return error(404, "Saved session not found.")
        except OverflowError:
            return error(429, "Maximum active sessions reached.")
        except (ValueError, KeyError, OSError):
            return error(400, "Invalid saved session.")
        except Exception:
            return error(503, "Unable to restore saved session.")
        registry.register(session.id)
        try:
            ticket = registry.invitation(session.id)
        except Exception:
            registry.forget(session.id)
            await service.remove(session.id)
            return error(409, "Unable to open restored session.")
        return JSONResponse({"session_id": session.id, "ticket": ticket}, status_code=201)

    async def ui_delete_saved_session(request: Request) -> Response:
        if service.session_storage is None:
            return error(503, "Saved sessions are not configured.")
        try:
            snapshot_id = request.path_params["snapshot_id"]
            service.session_storage.delete(snapshot_id)
            # A removed snapshot cannot remain an implicit overwrite target.
            # Multiple live sessions may have been restored from the same file.
            for session in service.sessions.values():
                if getattr(session, "saved_snapshot_id", None) == snapshot_id:
                    session.saved_snapshot_id = None
            return Response(status_code=204)
        except FileNotFoundError:
            return error(404, "Saved session not found.")
        except (ValueError, OSError):
            return error(400, "Invalid saved session.")

    async def ui_session_ticket(request: Request) -> Response:
        if not (ui is not None):
            raise AssertionError("Runtime invariant failed: ui is not None")
        from cli_agent.interfaces.web_ui_sessions import SessionOccupiedError
        try:
            ticket = ui["registry"].invitation(request.path_params["session_id"])
        except KeyError:
            return error(404, "Session not found.")
        except SessionOccupiedError as exc:
            return error(409, str(exc))
        return JSONResponse({"ticket": ticket})

    async def ui_session_delete(request: Request) -> Response:
        if not (ui is not None):
            raise AssertionError("Runtime invariant failed: ui is not None")
        registry = ui["registry"]
        session_id = request.path_params["session_id"]
        try:
            owner = registry.is_owner(
                session_id, request.headers.get("x-cli-agent-lease"), refresh=False
            )
            if owner:
                target = service.sessions[session_id]
                if target._busy and target._pending_interrupt is None:
                    return error(409, "Session is busy.")
            elif not registry.can_close(session_id):
                return error(409, "Session is open in another tab or busy.")
        except KeyError:
            return error(404, "Session not found.")
        registry.forget(session_id)
        if not await service.remove(session_id):
            return error(404, "Session not found.")
        return Response(status_code=204)

    async def ui_release(request: Request) -> Response:
        if not (ui is not None):
            raise AssertionError("Runtime invariant failed: ui is not None")
        try:
            async with checked_json(request) as body:
                if set(body) != {"session_id"} or not isinstance(body["session_id"], str):
                    return error(400, "Session-ID erforderlich.")
                if not ui["registry"].release(
                    body["session_id"], request.headers.get("x-cli-agent-lease")
                ):
                    return error(409, "Keine aktive Session-Bindung.")
                return Response(status_code=204)
        except ValueError as exc:
            return error(400, str(exc))

    async def ui_heartbeat(request: Request) -> Response:
        if not (ui is not None):
            raise AssertionError("Runtime invariant failed: ui is not None")
        try:
            async with checked_json(request) as body:
                if set(body) != {"session_id"} or not isinstance(body["session_id"], str):
                    return error(400, "Session-ID erforderlich.")
                if not ui["registry"].is_owner(
                    body["session_id"], request.headers.get("x-cli-agent-lease")
                ):
                    return error(409, "Session-Bindung ist abgelaufen.")
                return Response(status_code=204)
        except ValueError as exc:
            return error(400, str(exc))

    async def ui_render(request: Request) -> Response:
        from cli_agent.interfaces.web_ui import _render_markdown
        try:
            async with checked_json(request) as body:
                if set(body) != {"text"} or not isinstance(body["text"], str):
                    return error(400, "Text erwartet.")
                if len(body["text"].encode("utf-8")) > MAX_PROMPT_BYTES:
                    return error(400, "Text is too large.")
                return JSONResponse({"html": _render_markdown(body["text"])})
        except ValueError as exc:
            return error(400, str(exc))

    async def ui_evidences(request: Request) -> Response:
        """Trusted browser-only evidence access, separate from AG-UI state."""
        import secrets

        if (request.headers.get("x-cli-agent-browser") != "1"
                or not secrets.compare_digest(
                    request.headers.get("authorization", ""), "Bearer " + ui["token"])):
            return error(403, "Browser authentication required.")
        sid = request.path_params["session_id"]
        lease = request.headers.get("x-cli-agent-lease")

        def owned_session():
            if not ui["registry"].is_owner(sid, lease):
                raise PermissionError
            return service.sessions[sid]

        try:
            session = owned_session()
            if request.method == "GET":
                query = request.query_params
                if set(query) - {"run_id", "source_ref", "offset"} or any(len(query.getlist(key)) != 1 for key in query):
                    return error(400, "Unknown evidence query fields.")
                run_id = query.get("run_id", "main")
                ref = query.get("source_ref")
                if ref is None:
                    if "offset" in query:
                        return error(400, "Source reference required.")
                    snapshot = session.evidence_snapshot(run_id)
                else:
                    raw_offset = query.get("offset", "0")
                    if not raw_offset.isascii() or not raw_offset.isdecimal() or len(raw_offset) > 8:
                        return error(400, "Invalid source offset.")
                    if not ref or len(ref) > 80:
                        return error(400, "Invalid source reference.")
                    snapshot = session.evidence_source_snapshot(run_id, ref, int(raw_offset))
            else:
                # Mutations are coordinator-only. Reject rather than ignore a
                # supplied selector so a client cannot accidentally edit main.
                if request.query_params:
                    return error(400, "Evidence changes are only allowed in the main run.")
                async with checked_json(request, max_bytes=16_384) as body:
                    # Ownership and run status may have changed during body read.
                    session = owned_session()
                    snapshot = session.mutate_evidence(request.method, body)
            return JSONResponse(snapshot, headers={"Cache-Control": "no-store"})
        except PermissionError:
            return error(403, "Session does not belong to this tab.")
        except KeyError:
            return error(404, "Session, evidence run or source not found.")
        except RuntimeError as exc:
            return error(409, str(exc))
        except ValueError as exc:
            return error(400, str(exc))

    async def ui_system_prompt(request: Request) -> Response:
        """Browser-only, project-opt-in, tab-lease-bound session configuration."""
        import secrets

        if not getattr(ui.get("ui_config"), "allow_system_prompt_override", False):
            return error(403, "System prompt editing is disabled for this project.")
        if (request.headers.get("x-cli-agent-browser") != "1"
                or not secrets.compare_digest(
                    request.headers.get("authorization", ""), "Bearer " + ui["token"])):
            return error(403, "Browser authentication required.")
        sid = request.path_params["session_id"]
        lease = request.headers.get("x-cli-agent-lease")

        def owned_session():
            if not ui["registry"].is_owner(sid, lease):
                raise PermissionError
            return service.sessions[sid]

        try:
            session = owned_session()
            if request.method == "PATCH":
                async with checked_json(request) as body:
                    if set(body) != {"prompt"}:
                        return error(400, "Expected a prompt string or null to reset.")
                    # Revalidate ownership after receiving the body; update and
                    # idle-state check are synchronous on the event loop.
                    session = owned_session()
                    session.set_system_prompt_override(body["prompt"])
            return JSONResponse(session.system_prompt_snapshot(),
                                headers={"Cache-Control": "no-store"})
        except PermissionError:
            return error(403, "Session does not belong to this tab.")
        except KeyError:
            return error(404, "Session not found.")
        except RuntimeError as exc:
            return error(409, str(exc))
        except ValueError as exc:
            return error(400, str(exc))

    async def ui_command(request: Request) -> Response:
        """CLI-only commands are intentionally outside the AG-UI contract."""
        if not (ui is not None):
            raise AssertionError("Runtime invariant failed: ui is not None")
        from cli_agent.interfaces.web_ui import _web_ui_command_prompt
        try:
            async with checked_json(request) as body:
                if (set(body) - {"session_id", "command", "argument"}
                        or not isinstance(body.get("session_id"), str)):
                    return error(400, "Invalid Web UI command.")
                sid = body["session_id"]
                if not ui["registry"].is_owner(
                    sid, request.headers.get("x-cli-agent-lease")
                ):
                    return error(403, "Session does not belong to this tab.")
                prompt = _web_ui_command_prompt(
                    body.get("command"), body.get("argument")
                )
            session = service.sessions[sid]
            if session._pending_frontend:
                return error(409, "Pending frontend tool calls must be answered first.")
            # Local commands still run on the same MCP-owning worker.
            run = session.submit(prompt, require_listener=False)
            while not run.done:
                run.changed.clear()
                if not run.done:
                    await run.changed.wait()
            if run.status != "completed":
                return error(503, run.error or "Befehl fehlgeschlagen.")
            return JSONResponse({"answer": run.answer or ""})
        except KeyError:
            return error(404, "Session not found.")
        except RuntimeError:
            return error(409, "Session is busy.")
        except ValueError as exc:
            return error(400, str(exc))


    return {name: handler for name, handler in (
        ("browser_security_headers", browser_security_headers),
        ("ui_index", ui_index),
        ("ui_css", ui_css),
        ("ui_theme_css", ui_theme_css),
        ("ui_project_css", ui_project_css),
        ("ui_favicon_svg", ui_favicon_svg),
        ("ui_icon_image", ui_icon_image),
        ("ui_js", ui_js),
        ("ui_i18n", ui_i18n),
        ("ui_locales", ui_locales),
        ("ui_locale", ui_locale),
        ("ui_bootstrap", ui_bootstrap),
        ("ui_sessions", ui_sessions),
        ("ui_session_new", ui_session_new),
        ("ui_saved_sessions", ui_saved_sessions),
        ("ui_save_session", ui_save_session),
        ("ui_load_saved_session", ui_load_saved_session),
        ("ui_delete_saved_session", ui_delete_saved_session),
        ("ui_session_ticket", ui_session_ticket),
        ("ui_session_delete", ui_session_delete),
        ("ui_release", ui_release),
        ("ui_heartbeat", ui_heartbeat),
        ("ui_render", ui_render),
        ("ui_system_prompt", ui_system_prompt),
        ("ui_evidences", ui_evidences),
        ("ui_command", ui_command),
    )}
