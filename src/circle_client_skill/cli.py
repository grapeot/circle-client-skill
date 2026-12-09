from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import webbrowser
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from .client import (
    SIGNED_IN_PROBE_PATH,
    CircleClient,
    CircleClientError,
    cookie_domain_matches,
    is_closed_error,
    is_login_url,
    is_navigation_error,
    origin_of,
    signed_in_from_response,
)
from .config import (
    ConfigurationError,
    build_settings_from_cookies,
    jwt_expiration,
    load_settings,
    parse_curl,
    save_settings,
)
from .course_admin import (
    UploadCache,
    build_parts,
    check_section_name,
    check_transcript,
    connect_page,
    editor_url,
    fill_lesson,
    load_manifest,
    manifest_summary,
    mmss,
    parse_chapters,
    set_media_settings,
    upload_featured_video,
)
from .dashboard import create_dashboard_server
from .formatters import (
    format_auth_status,
    format_chat_messages_table,
    format_comment_threads,
    format_count,
    format_course_lessons,
    format_fetch_summary,
    format_lesson_card,
    format_mention_sgids_table,
    format_mentions_table,
    format_mutation_dryrun,
    format_mutation_result,
    format_open_plan,
    format_open_result,
    format_post_card,
    format_posts_table,
    format_space_card,
    format_spaces_table,
    format_unreplied_table,
)
from .opener import CATEGORIES, default_opener, open_sequentially, plan_targets
from .reactions import resolve_unicode
from .rich_text import build_rich_text_body


def _print_json(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _resolve_room_uuid(client: CircleClient, args: argparse.Namespace) -> str:
    section_id = getattr(args, "section_id", None)
    lesson_id = getattr(args, "lesson_id", None)
    if section_id is not None or lesson_id is not None:
        if args.room_uuid:
            raise ValueError(
                "pass --room-uuid, --space-id, or --space-id with --section-id and --lesson-id, not a mix"
            )
        if section_id is None or lesson_id is None or getattr(args, "space_id", None) is None:
            raise ValueError("lesson room requires --space-id, --section-id, and --lesson-id")
        lesson = client.get_course_lesson(args.space_id, section_id, lesson_id)
        room_uuid = lesson.get("chat_room_uuid")
        if not isinstance(room_uuid, str) or not room_uuid:
            raise ValueError(
                f"Lesson {lesson_id} has no discussion room "
                f"(comments_enabled={lesson.get('comments_enabled')})"
            )
        return room_uuid
    if args.room_uuid:
        return args.room_uuid
    space = client.get_space(args.space_id)
    room_uuid = space.get("chat_room_uuid")
    if not isinstance(room_uuid, str) or not room_uuid:
        raise ValueError(f"Space {args.space_id} has no chat_room_uuid")
    return room_uuid


def _rich_text_from_args(args: argparse.Namespace) -> tuple[dict, str, int]:
    text = getattr(args, "text", None)
    tiptap_file = getattr(args, "tiptap_file", None)
    tiptap_json = getattr(args, "tiptap_json", None)
    mention_sgids = list(getattr(args, "mention_sgid", None) or [])
    chosen = sum(value is not None for value in (text, tiptap_file, tiptap_json))
    if chosen != 1:
        raise ValueError("pass exactly one of --text, --tiptap-file, or --tiptap-json")
    if text is None and mention_sgids:
        raise ValueError("--mention-sgid is only valid with --text")
    if text is not None:
        return build_rich_text_body(text, mention_sgids or None), text[:100], len(mention_sgids)
    raw = Path(tiptap_file).read_text(encoding="utf-8") if tiptap_file is not None else str(tiptap_json)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("tiptap body must be a JSON object") from exc
    if not isinstance(parsed, dict):
        raise ValueError("tiptap body must be a JSON object")
    return parsed, "tiptap body", 0


def _directional_page_sizes(args: argparse.Namespace) -> tuple[int, int]:
    if args.direction == "next":
        return 0, args.next_per_page or args.previous_per_page
    return args.previous_per_page or args.next_per_page, 0


def _safe_error_message(message: str) -> str:
    message = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+", "Bearer ***", message)
    return re.sub(
        r"(?i)([\"']?(?:authorization|cookie|x-csrf-token|csrf_token)[\"']?\s*[:=]\s*)"
        r"([\"']?)[^\"'\s,}\]]+",
        r"\1\2***",
        message,
    )


def _read_curl(args: argparse.Namespace) -> str:
    if args.from_clipboard:
        try:
            return subprocess.run(
                ["pbpaste"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        except (FileNotFoundError, subprocess.CalledProcessError) as exc:
            raise ConfigurationError("Could not read the macOS clipboard") from exc
    if args.stdin:
        return sys.stdin.read()
    if args.file:
        return Path(args.file).read_text(encoding="utf-8")
    raise ConfigurationError("Choose --from-clipboard, --stdin, or --file")


def cmd_configure(args: argparse.Namespace) -> None:
    settings = parse_curl(_read_curl(args))
    env_path = Path(args.env_file)
    save_settings(settings, env_path)
    expiration = jwt_expiration(settings.authorization)
    print(
        json.dumps(
            {
                "success": True,
                "env_file": str(env_path.resolve()),
                "host": urlsplit(settings.notifications_url).netloc,
                "cookie_saved": bool(settings.cookie),
                "jwt_expires_at": expiration.isoformat() if expiration else None,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_auth_status(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    expiration = jwt_expiration(settings.authorization) if settings.authorization else None
    now = datetime.now(UTC)
    status = {
        "configured": True,
        "host": urlsplit(settings.notifications_url).netloc,
        "cookie_present": bool(settings.cookie),
        "csrf_present": bool(settings.csrf_token),
        "jwt_present": bool(settings.authorization),
        "jwt_expires_at": expiration.isoformat() if expiration else None,
        "jwt_expired": expiration <= now if expiration else None,
    }
    if getattr(args, "check", False):
        try:
            status["signed_in"] = CircleClient(settings).session_is_signed_in()
        except CircleClientError as exc:
            status["signed_in"] = None
            status["signed_in_error"] = str(exc)
    print(json.dumps(status, ensure_ascii=False, indent=2) if args.json else format_auth_status(status))


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}") from None
    if number <= 0:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}")
    return number


def cmd_configure_browser(args: argparse.Namespace) -> None:
    """Open a visible browser, let the user log in, extract cookies to .env."""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise ConfigurationError(
            "Playwright is not installed. Install with: uv pip install -e '.[browser]' "
            "then run: python -m playwright install chromium"
        ) from None

    import asyncio

    def _warn(message: str) -> None:
        print(f"warning: {message}", file=sys.stderr, flush=True)

    async def _safe_eval(page, expression: str, label: str):
        # A login redirect can destroy the execution context mid-call; retry only that.
        for _ in range(5):
            try:
                return await page.evaluate(expression)
            except Exception as exc:  # classified below
                if not is_navigation_error(exc):
                    _warn(f"could not read {label}: {type(exc).__name__}")
                    return None
                with contextlib.suppress(Exception):
                    await page.wait_for_load_state("domcontentloaded", timeout=10000)
                await asyncio.sleep(1)
        _warn(f"could not read {label}: page kept navigating")
        return None

    async def _run() -> dict:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=False)
            context = await browser.new_context()
            page = await context.new_page()
            await page.goto(args.url, wait_until="domcontentloaded")

            print(
                json.dumps(
                    {
                        "action": "browser_opened",
                        "url": args.url,
                        "message": "Please log in to your Circle community. The script continues "
                        "automatically once a signed-in session is detected (seeing the feed "
                        "is not enough on communities with public spaces).",
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                flush=True,
            )

            # Public communities show the feed to anonymous visitors, so neither the URL
            # nor a 200 from /internal_api/spaces proves a login. Poll an endpoint that
            # answers 401 to anonymous sessions, on whatever host the tab has reached
            # (the default app.circle.so URL can redirect to the community's own domain).
            requested_origin = origin_of(args.url)
            deadline = asyncio.get_running_loop().time() + args.timeout
            signed_in_origin = None
            while asyncio.get_running_loop().time() < deadline:
                if page.is_closed() or not browser.is_connected():
                    raise ConfigurationError(
                        "The browser window was closed before login completed; nothing was saved."
                    )
                # Never probe the SSO/login host: it is not the community.
                candidates = [requested_origin]
                page_origin = origin_of(page.url)
                if page_origin and page_origin not in candidates and not is_login_url(page.url):
                    candidates.append(page_origin)
                for origin in candidates:
                    try:
                        response = await context.request.get(
                            f"{origin}{SIGNED_IN_PROBE_PATH}",
                            headers={"Accept": "application/json"},
                            max_redirects=0,
                        )
                        if signed_in_from_response(
                            response.status, response.headers.get("content-type")
                        ):
                            signed_in_origin = origin
                            break
                    except Exception as exc:  # classified below
                        if is_closed_error(exc):
                            raise ConfigurationError(
                                "The browser window was closed before login completed; "
                                "nothing was saved."
                            ) from None
                if signed_in_origin:
                    break
                await asyncio.sleep(2)
            if signed_in_origin is None:
                with contextlib.suppress(Exception):
                    await browser.close()
                raise ConfigurationError(
                    "Timed out waiting for a signed-in session; nothing was saved. "
                    "Log in inside the opened window, then rerun configure-browser."
                )

            # The session cookie can be set while the tab is still on the sign-in page or
            # mid-redirect. Land on the community itself before reading page state.
            if is_login_url(page.url) or origin_of(page.url) != signed_in_origin:
                with contextlib.suppress(Exception):
                    await page.goto(signed_in_origin, wait_until="domcontentloaded")
            with contextlib.suppress(Exception):
                await page.wait_for_load_state("networkidle", timeout=15000)
            await asyncio.sleep(1)

            cookies = await context.cookies()
            target_domain = urlsplit(signed_in_origin).hostname or ""
            # Keep exactly the cookies the browser sends to this host (incl. parent-domain ones).
            relevant = [
                c for c in cookies if cookie_domain_matches(c.get("domain", ""), target_domain)
            ]
            if not relevant:
                raise ConfigurationError(
                    f"No cookies found for {target_domain}. Make sure you are logged in."
                )

            cookie_header = "; ".join(f'{c["name"]}={c["value"]}' for c in relevant)
            csrf = next((c for c in relevant if c["name"] == "csrf_token"), None)
            csrf_value = csrf["value"] if csrf else None

            user_agent = await _safe_eval(page, "() => navigator.userAgent", "user agent")
            frontend_version = await _safe_eval(
                page,
                "() => window.CIRCLE_APP_VERSION || "
                "document.documentElement.getAttribute('data-circle-frontend-version') || null",
                "frontend version",
            )
            community_id = await _safe_eval(
                page,
                "() => { try { "
                "const ctx = JSON.parse(localStorage.getItem('V1-PunditUserContext') || '{}'); "
                "const c = ctx.state?.current_community || ctx.current_community || {}; "
                "return String(c.id || ''); "
                "} catch(e) { return ''; } }",
                "community id",
            )
            community_id = community_id or None

            await browser.close()

            return {
                "community_url": signed_in_origin,
                "cookie_header": cookie_header,
                "csrf_token": csrf_value,
                "user_agent": user_agent,
                "frontend_version": frontend_version,
                "community_id": community_id,
                "cookie_count": len(relevant),
            }

    result = asyncio.run(_run())

    settings = build_settings_from_cookies(
        community_url=result["community_url"],
        cookie_header=result["cookie_header"],
        csrf_token=result["csrf_token"],
        user_agent=result["user_agent"],
        frontend_version=result["frontend_version"],
        community_id=result["community_id"],
    )
    env_path = Path(args.env_file)
    save_settings(settings, env_path)

    print(
        json.dumps(
            {
                "success": True,
                "env_file": str(env_path.resolve()),
                "host": urlsplit(result["community_url"]).netloc,
                "cookie_count": result["cookie_count"],
                "csrf_saved": bool(result["csrf_token"]),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_open_browser(args: argparse.Namespace) -> None:
    """Open a visible Chrome logged in with the saved session; never writes Circle data."""
    from .visible_browser import open_visible_browser

    settings = load_settings(Path(args.env_file))
    result = open_visible_browser(
        settings,
        path=args.path,
        url=args.url,
        port=args.port,
        profile_dir=Path(args.profile_dir),
        chrome=args.chrome,
        settle_ms=args.settle_ms,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


def cmd_fetch(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    document = CircleClient(settings, timeout=args.timeout).fetch_notifications(
        group=args.group,
        per_page=args.per_page,
        max_pages=args.max_pages,
        stop_after_consecutive_read=args.stop_after_consecutive_read,
    )
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = {
        "success": True,
        "output": str(output.resolve()),
        "count": document["count"],
        "pages_fetched": document["source"]["pages_fetched"],
        "per_page": document["source"]["per_page"],
    }
    if args.json:
        _print_json(summary)
    else:
        print(format_fetch_summary({**summary, "host": document["source"]["host"], "output": args.output}))


def cmd_count(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    result = CircleClient(settings, timeout=args.timeout).get_notification_count()
    if args.json:
        _print_json({"success": True, "count": result["count"]})
    else:
        print(format_count(result["count"]))


def cmd_reset_count(args: argparse.Namespace) -> None:
    if args.execute and args.confirm != "RESET-COUNT":
        raise ValueError("Live execution requires --confirm RESET-COUNT")
    settings = load_settings(Path(args.env_file))
    result = CircleClient(settings, timeout=args.timeout).reset_notification_count(
        execute=args.execute
    )
    if args.json:
        _print_json(result)
    elif result.get("dry_run"):
        print(format_mutation_dryrun(result))
    else:
        print(format_mutation_result(result, "reset-count"))


def cmd_mark_notification_read(args: argparse.Namespace) -> None:
    if args.execute and args.confirm != "MARK-NOTIFICATION-READ":
        raise ValueError("Live execution requires --confirm MARK-NOTIFICATION-READ")
    settings = load_settings(Path(args.env_file))
    result = CircleClient(settings, timeout=args.timeout).mark_notification_read(
        args.notification_id, execute=args.execute
    )
    if args.json:
        _print_json(result)
    elif result.get("dry_run"):
        print(format_mutation_dryrun(result))
    else:
        print(format_mutation_result(result, "mark-notification-read"))


def cmd_get_flagged_content(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    result = CircleClient(settings, timeout=args.timeout).get_flagged_content(args.flagged_content_id)
    _print_json(result)


def cmd_moderate_post(args: argparse.Namespace) -> None:
    confirmation = f"{args.moderation_action.upper()}-POST"
    if args.execute and args.confirm != confirmation:
        raise ValueError(f"Live execution requires --confirm {confirmation}")
    settings = load_settings(Path(args.env_file))
    result = CircleClient(settings, timeout=args.timeout).moderate_post(
        args.flagged_content_id, action=args.moderation_action,
        expected_post_id=args.post_id, expected_space_id=args.space_id,
        note=getattr(args, "note", None), execute=args.execute,
    )
    if args.json:
        _print_json(result)
    elif result.get("dry_run"):
        print(format_mutation_dryrun(result))
    else:
        print(f"OK: post #{args.post_id} {result['status']} (readback verified)")


def cmd_react(args: argparse.Namespace) -> None:
    if args.execute and args.confirm != "REACT":
        raise ValueError("Live execution requires --confirm REACT")
    if bool(args.emoji) == bool(args.unicode_code):
        raise ValueError("provide exactly one of --emoji or --unicode")
    unicode_code = resolve_unicode(args.emoji or args.unicode_code)
    settings = load_settings(Path(args.env_file))
    result = CircleClient(settings, timeout=args.timeout).create_reaction(
        "chat_room_message", args.message_id, unicode_code, execute=args.execute
    )
    if args.json:
        _print_json(result)
    elif result.get("dry_run"):
        print(format_mutation_dryrun({**result, "operation": "react"}))
    else:
        print(format_mutation_result(result, "react"))


def cmd_open_notifications(args: argparse.Namespace) -> None:
    document = json.loads(Path(args.input).read_text(encoding="utf-8"))
    plan = plan_targets(
        document,
        category=args.category,
        order=args.order,
        dedupe=args.dedupe,
    )
    targets = plan["targets"]
    if args.execute:
        if not args.confirm == "OPEN-NOTIFICATIONS":
            raise ValueError("Live execution requires --confirm OPEN-NOTIFICATIONS")
        if not targets:
            raise ValueError("No openable notification URLs matched the requested category")
        opener = args.opener or default_opener()
        if not opener:
            raise OSError("No URL opener found (looked for 'open' and 'xdg-open'); pass --opener")
        outcome = open_sequentially(
            targets,
            interval=args.interval,
            opener=opener,
            background=args.background,
        )
        result = {"success": True, "dry_run": False, **{k: plan[k] for k in ("category", "host")}, **outcome}
        if args.json:
            _print_json(result)
        else:
            print(format_open_result(outcome))
    elif args.json:
        _print_json({"success": True, "dry_run": True, **plan})
    else:
        print(format_open_plan(plan))


def cmd_dashboard(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    server, url = create_dashboard_server(
        settings, port=args.port, state_dir=Path(args.directory), timeout=args.timeout, serve_origin=args.serve_origin
    )
    if not args.no_open:
        webbrowser.open(url)
    print(
        json.dumps({"success": True, "url": url, "pid": os.getpid()}, ensure_ascii=False),
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


def cmd_spaces(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    result = CircleClient(settings, timeout=args.timeout).list_spaces()
    spaces = result.get("records", result) if isinstance(result, dict) else result
    if args.json:
        _print_json({"success": True, "count": len(spaces), "spaces": spaces})
    else:
        print(format_spaces_table(spaces))


def cmd_get_space(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    space = CircleClient(settings, timeout=args.timeout).get_space(args.space_id)
    print(json.dumps(space, ensure_ascii=False, indent=2) if args.json else format_space_card(space))


def cmd_list_posts(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    client = CircleClient(settings, timeout=args.timeout)
    result = client.list_posts(
        space_id=args.space_id, page=args.page, per_page=args.per_page
    )
    records = result.get("records", [])
    if args.with_counts:
        # Circle's post-list endpoint does not return per-post likes/comments
        # counts. Fetch each post's comment count with a per_page=1 probe. This
        # is N+1; opt in explicitly with --with-counts. Post-level likes count
        # is not available via the member-session API at all.
        for post in records:
            post_id = post.get("id")
            if post_id is None:
                continue
            try:
                comments = client.list_comments(post_id, per_page=1, page=1)
                post["comments_count"] = comments.get("count", 0)
            except CircleClientError:
                post["comments_count"] = None
    if args.full:
        posts = records
    else:
        posts = [{"id": p.get("id"), "name": p.get("name"), "slug": p.get("slug"),
                    "published_at": p.get("published_at"), "community_member_id": p.get("community_member_id"),
                    "comments_count": p.get("comments_count")}
                   for p in records]
    if args.json:
        _print_json({
            "success": True,
            "count": result.get("count", len(records)),
            "page": result.get("page", args.page),
            "per_page": result.get("per_page", args.per_page),
            "has_next_page": result.get("has_next_page"),
            "posts": posts,
        })
    else:
        print(format_posts_table(records, args.full))


def cmd_get_post(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    result = CircleClient(settings, timeout=args.timeout).get_post(
        space_id=args.space_id, slug=args.slug
    )
    post = result if isinstance(result, dict) else {}
    if args.json and args.extract_text:
        tiptap = post.get("tiptap_body", {})
        tiptap_body = tiptap.get("body", tiptap)
        def _extract_text(node: object) -> str:
            if isinstance(node, dict):
                if "text" in node:
                    return str(node["text"])
                parts = []
                for c in node.get("content", []):
                    parts.append(_extract_text(c))
                return "".join(parts)
            if isinstance(node, list):
                return "".join(_extract_text(n) for n in node)
            return ""
        post = {
            "id": post.get("id"),
            "name": post.get("name"),
            "slug": post.get("slug"),
            "space_id": post.get("space_id"),
            "space_name": post.get("space_name"),
            "community_member_id": post.get("community_member_id"),
            "published_at": post.get("published_at"),
            "body_text": _extract_text(tiptap_body),
        }
    if args.json:
        _print_json({"success": True, "post": post})
    else:
        print(format_post_card(post))


_PRIVATE_RECORD_KEYS = ("email",)


def _strip_private(value: object, *, include_email: bool) -> object:
    if include_email:
        return value
    if isinstance(value, list):
        return [_strip_private(item, include_email=False) for item in value]
    if isinstance(value, dict):
        return {
            key: _strip_private(item, include_email=False)
            for key, item in value.items()
            if key not in _PRIVATE_RECORD_KEYS
        }
    return value


def _write_private(path: Path, text: str) -> None:
    """Write sensitive JSON as mode 0600 before any payload bytes are visible."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    os.chmod(path, 0o600)


def _emit_read(payload: dict[str, object], args: argparse.Namespace) -> None:
    if args.output:
        _write_private(Path(args.output), json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    if args.json or not args.output:
        _print_json(payload)
    else:
        print(f"wrote {payload.get('count', 0)} records to {args.output}")


def cmd_event_attendees(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    client = CircleClient(settings, timeout=args.timeout)
    if args.all:
        pages = list(
            client.iter_event_attendees(
                args.space_id,
                args.slug,
                role=args.role,
                per_page=args.per_page,
                max_pages=args.max_pages,
            )
        )
        records = [record for page in pages for record in page["records"]]
        first = pages[0]["payload"] if pages else {}
        payload = {
            "success": True,
            "count": len(records),
            "pages_fetched": len(pages),
            "total_confirmed_record_count": first.get("total_confirmed_record_count"),
            "records": records,
        }
    else:
        result = client.list_event_attendees(
            args.space_id,
            args.slug,
            role=args.role,
            page=args.page,
            per_page=args.per_page,
        )
        records = result.get("records", [])
        payload = {
            "success": True,
            "count": len(records) if isinstance(records, list) else 0,
            "page": result.get("page", args.page),
            "per_page": result.get("per_page", args.per_page),
            "has_next_page": result.get("has_next_page"),
            "total_confirmed_record_count": result.get("total_confirmed_record_count"),
            "records": records,
        }
    _emit_read(_strip_private(payload, include_email=args.include_email), args)


def cmd_catalog(args: argparse.Namespace) -> None:
    client = CircleClient(load_settings(Path(args.env_file)), timeout=args.timeout)
    if args.catalog_action == "get":
        method = client.get_paywall if args.command == "paywalls" else client.get_coupon
        payload = method(args.id)
    elif args.command == "paywalls":
        payload = client.list_paywalls(
            statuses=tuple(args.status or ("draft", "active", "inactive")),
            types=tuple(args.type or ("space", "event")),
        )
    else:
        payload = client.list_coupons(statuses=tuple(args.status) if args.status else None)
    _emit_read(payload, args)


def cmd_member_profile(args: argparse.Namespace) -> None:
    if args.all_posts and args.posts:
        raise ValueError("pass only one of --posts and --all-posts")
    settings = load_settings(Path(args.env_file))
    client = CircleClient(settings, timeout=args.timeout)
    profile = client.get_member_profile(args.public_uid)
    if args.all_posts:
        pages = list(
            client.iter_member_posts(
                args.public_uid, per_page=args.per_page, max_pages=args.max_pages
            )
        )
        posts = [record for page in pages for record in page["records"]]
        last = pages[-1]["payload"] if pages else {}
        post_meta = {
            "pages_fetched": len(pages),
            "has_next_page": last.get("has_next_page"),
        }
    elif args.posts:
        result = client.list_member_posts(
            args.public_uid, page=1, per_page=args.posts
        )
        posts = result.get("records", [])
        post_meta = {
            "page": result.get("page", 1),
            "per_page": result.get("per_page", args.posts),
            "has_next_page": result.get("has_next_page"),
        }
    else:
        posts = []
        post_meta = {}
    payload = {
        "success": True,
        "profile": profile,
        "posts_count": profile.get("posts_count") if isinstance(profile, dict) else None,
        "count": len(posts) if isinstance(posts, list) else 0,
        "posts": posts,
        **post_meta,
    }
    _emit_read(_strip_private(payload, include_email=args.include_email), args)


def cmd_create_post(args: argparse.Namespace) -> None:
    if args.execute and args.confirm != "CREATE-POST":
        raise ValueError("Live execution requires --confirm CREATE-POST")
    settings = load_settings(Path(args.env_file))
    client = CircleClient(settings, timeout=args.timeout)
    if not args.execute:
        preflight = {
            "success": True,
            "dry_run": True,
            "operation": "create_post",
            "space_id": args.space_id,
            "name": args.name,
            "user_id": args.user_id,
            "csrf_present": bool(settings.csrf_token),
            "cookie_present": bool(settings.cookie),
        }
        print(json.dumps(preflight, ensure_ascii=False, indent=2) if args.json else format_mutation_dryrun(preflight))
        return
    result = client.create_post(
        space_id=args.space_id, name=args.name, user_id=args.user_id, status=args.status
    )
    payload = {"success": True, "dry_run": False, "post": result}
    if args.json:
        _print_json(payload)
    else:
        print(format_mutation_result({"post": {"space_id": args.space_id, **result}}, "create-post"))


def cmd_update_post(args: argparse.Namespace) -> None:
    if args.execute and args.confirm != "UPDATE-POST":
        raise ValueError("Live execution requires --confirm UPDATE-POST")
    settings = load_settings(Path(args.env_file))
    client = CircleClient(settings, timeout=args.timeout)
    if not args.execute:
        preflight = {
            "success": True,
            "dry_run": True,
            "operation": "update_post",
            "space_id": args.space_id,
            "post_id": args.post_id,
            "slug": args.slug,
            "name": args.name,
            "user_id": args.user_id,
            "csrf_present": bool(settings.csrf_token),
        }
        print(json.dumps(preflight, ensure_ascii=False, indent=2) if args.json else format_mutation_dryrun(preflight))
        return
    result = client.update_post(
        space_id=args.space_id, slug=args.slug, post_id=args.post_id, name=args.name, user_id=args.user_id
    )
    payload = {"success": True, "dry_run": False, "post": result}
    if args.json:
        _print_json(payload)
    else:
        print(format_mutation_result({"post": {"space_id": args.space_id, **result}}, "update-post"))


def cmd_delete_post(args: argparse.Namespace) -> None:
    if args.execute and args.confirm != "DELETE-POST":
        raise ValueError("Live execution requires --confirm DELETE-POST")
    settings = load_settings(Path(args.env_file))
    client = CircleClient(settings, timeout=args.timeout)
    if not args.execute:
        preflight = {
            "success": True,
            "dry_run": True,
            "operation": "delete_post",
            "space_id": args.space_id,
            "slug": args.slug,
            "csrf_present": bool(settings.csrf_token),
        }
        print(json.dumps(preflight, ensure_ascii=False, indent=2) if args.json else format_mutation_dryrun(preflight))
        return
    client.delete_post(space_id=args.space_id, slug=args.slug)
    payload = {"success": True, "dry_run": False, "deleted": True, "slug": args.slug}
    print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json else format_mutation_result(payload, "delete-post"))


def cmd_reply_post(args: argparse.Namespace) -> None:
    if args.execute and args.confirm != "REPLY-POST":
        raise ValueError("Live execution requires --confirm REPLY-POST")
    settings = load_settings(Path(args.env_file))
    client = CircleClient(settings, timeout=args.timeout)
    if not args.execute:
        preflight = {
            "success": True,
            "dry_run": True,
            "operation": "reply_post",
            "post_id": args.post_id,
            "text": args.text[:100],
            "csrf_present": bool(settings.csrf_token),
        }
        print(json.dumps(preflight, ensure_ascii=False, indent=2) if args.json else format_mutation_dryrun(preflight))
        return
    result = client.create_comment(post_id=args.post_id, text=args.text)
    payload = {"success": True, "dry_run": False, "comment": result}
    if args.json:
        _print_json(payload)
    else:
        print(format_mutation_result({"comment": result, "post_id": args.post_id}, "reply-post"))


def cmd_upload_image(args: argparse.Namespace) -> None:
    if args.execute and args.confirm != "UPLOAD-IMAGE":
        raise ValueError("Live execution requires --confirm UPLOAD-IMAGE")
    settings = load_settings(Path(args.env_file))
    client = CircleClient(settings, timeout=args.timeout)
    if not args.execute:
        preflight = {
            "success": True,
            "dry_run": True,
            "operation": "upload_image",
            "file": args.file,
            "csrf_present": bool(settings.csrf_token),
        }
        print(json.dumps(preflight, ensure_ascii=False, indent=2) if args.json else format_mutation_dryrun(preflight))
        return
    result = client.upload_image(args.file)
    direct_upload = result.get("direct_upload", {})
    payload = {
        "success": True,
        "dry_run": False,
        "signed_id": result.get("signed_id"),
        "url": direct_upload.get("url"),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json else format_mutation_result(payload, "upload-image"))


def cmd_chat_send(args: argparse.Namespace) -> None:
    if args.execute and args.confirm != "CHAT-SEND":
        raise ValueError("Live execution requires --confirm CHAT-SEND")
    settings = load_settings(Path(args.env_file))
    client = CircleClient(settings, timeout=args.timeout)
    room_uuid = _resolve_room_uuid(client, args)
    mention_sgids = args.mention_sgid or []
    if not args.execute:
        preflight = {
            "success": True,
            "dry_run": True,
            "operation": "chat_send",
            "chat_room_uuid": room_uuid,
            "participant_id": args.participant_id,
            "text": args.text[:100],
            "parent_message_id": args.parent_message_id,
            "mentions": len(mention_sgids),
            "csrf_present": bool(settings.csrf_token),
        }
        print(json.dumps(preflight, ensure_ascii=False, indent=2) if args.json else format_mutation_dryrun(preflight))
        return
    result = client.send_chat_message(
        chat_room_uuid=room_uuid,
        chat_room_participant_id=args.participant_id,
        text=args.text,
        parent_message_id=args.parent_message_id,
        mention_sgids=mention_sgids or None,
    )
    payload = {"success": True, "dry_run": False, "message": result}
    if args.json:
        _print_json(payload)
    else:
        print(format_mutation_result({"message": result, "chat_room_uuid": room_uuid}, "chat-send"))


def cmd_list_chat_messages(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    client = CircleClient(settings, timeout=args.timeout)
    room_uuid = _resolve_room_uuid(client, args)
    previous_per_page, next_per_page = _directional_page_sizes(args)
    result = client.list_chat_messages(
        chat_room_uuid=room_uuid,
        previous_per_page=previous_per_page,
        next_per_page=next_per_page,
        cursor=args.cursor,
    )
    # Circle's chat API always returns messages ascending. The room-level view
    # is a feed, so surface the newest entry first while leaving pagination
    # cursors (first_id/last_id/has_*) untouched. `list-chat-replies` keeps
    # ascending because a thread is read top-down.
    result = {**result, "records": list(reversed(result.get("records", [])))}
    records = result["records"]
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else format_chat_messages_table(records, result))


def cmd_list_chat_replies(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    client = CircleClient(settings, timeout=args.timeout)
    room_uuid = _resolve_room_uuid(client, args)
    previous_per_page, next_per_page = _directional_page_sizes(args)
    result = client.fetch_chat_replies(
        chat_room_uuid=room_uuid,
        parent_message_id=args.parent_message_id,
        previous_per_page=previous_per_page,
        next_per_page=next_per_page,
        cursor=args.cursor,
    )
    records = result.get("records", [])
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else format_chat_messages_table(records, result))


def _find_unreplied(roots: list[dict], member_id: int, limit: int) -> list[dict]:
    if limit < 1:
        raise ValueError("limit must be positive")
    unreplied = []
    for root in roots:
        participants = root.get("thread_participants_preview") or []
        participated = any(
            isinstance(participant, dict)
            and participant.get("community_member_id") == member_id
            for participant in participants
        )
        if not participated:
            unreplied.append(root)
    unreplied.sort(key=lambda message: str(message.get("created_at") or ""), reverse=True)
    return unreplied[:limit]


def cmd_unreplied(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    client = CircleClient(settings, timeout=args.timeout)
    room_uuid = _resolve_room_uuid(client, args)
    messages = _find_unreplied(
        client.scan_chat_roots(room_uuid),
        args.member_id,
        args.limit,
    )
    print(json.dumps(messages, ensure_ascii=False, indent=2) if args.json else format_unreplied_table(messages))


def cmd_course_lessons(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    space = CircleClient(settings, timeout=args.timeout).get_space(args.space_id)
    sections = space.get("course_sections") or []
    if not sections:
        raise ValueError(f"Space {args.space_id} has no course_sections; not a course space?")
    if args.json:
        _print_json({"success": True, "space_id": args.space_id, "sections": sections})
    else:
        print(format_course_lessons(sections))


def cmd_course_lesson(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    lesson = CircleClient(settings, timeout=args.timeout).get_course_lesson(
        args.space_id, args.section_id, args.lesson_id
    )
    print(json.dumps(lesson, ensure_ascii=False, indent=2) if args.json else format_lesson_card(lesson))


def cmd_lesson_comments(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    client = CircleClient(settings, timeout=args.timeout)
    lesson = client.get_course_lesson(args.space_id, args.section_id, args.lesson_id)
    room_uuid = lesson.get("chat_room_uuid")
    if not isinstance(room_uuid, str) or not room_uuid:
        raise ValueError(
            f"Lesson {args.lesson_id} has no discussion room "
            f"(comments_enabled={lesson.get('comments_enabled')})"
        )
    previous_per_page, next_per_page = _directional_page_sizes(args)
    result = client.list_chat_messages(
        chat_room_uuid=room_uuid,
        previous_per_page=previous_per_page,
        next_per_page=next_per_page,
        cursor=args.cursor,
    )
    # The chat endpoint can ignore per-page params on small rooms and return
    # every root at once; enforce the requested window client-side so
    # --previous-per-page / --next-per-page behave as documented.
    records_asc = list(result.get("records", []))
    window = previous_per_page if args.direction == "previous" else next_per_page
    if window and len(records_asc) > window:
        records_asc = (
            records_asc[-window:] if args.direction == "previous" else records_asc[:window]
        )
    # Same output contract as list-chat-messages: feed view is newest-first
    # while pagination cursors keep the ascending original page.
    result = {**result, "records": list(reversed(records_asc))}
    roots = result["records"]
    focus = getattr(args, "focus", None)
    if focus is not None:
        matched = [root for root in roots if root.get("id") == focus]
        if matched:
            roots = matched
    threads: dict[int, list] = {}
    for root in roots:
        if not root.get("replies_count"):
            continue
        page = client.fetch_chat_replies(
            room_uuid, root["id"], next_per_page=args.threads_per_page
        )
        threads[root["id"]] = page.get("records", [])
    if focus is not None and not any(root.get("id") == focus for root in roots):
        owner = None
        for root in roots:
            replies = threads.get(root.get("id"), [])
            if any(isinstance(reply, dict) and reply.get("id") == focus for reply in replies):
                owner = root
                break
        if owner is None:
            raise ValueError(f"message {focus} not found among roots or fetched replies")
        roots = [owner]
        threads = {owner["id"]: threads.get(owner["id"], [])}
    if args.json:
        _print_json(
            {
                "success": True,
                "lesson_id": args.lesson_id,
                "chat_room_uuid": room_uuid,
                "total_count": result.get("total_count"),
                "first_id": result.get("first_id"),
                "last_id": result.get("last_id"),
                "has_previous_page": result.get("has_previous_page"),
                "has_next_page": result.get("has_next_page"),
                "roots": roots,
                "threads": threads,
            }
        )
    else:
        print(format_chat_messages_table(roots, result))
        rendered = format_comment_threads(threads)
        if rendered:
            print()
            print(rendered)


def cmd_update_chat_message(args: argparse.Namespace) -> None:
    if args.execute and args.confirm != "UPDATE-CHAT-MESSAGE":
        raise ValueError("Live execution requires --confirm UPDATE-CHAT-MESSAGE")
    rich_text_body, preview, mention_count = _rich_text_from_args(args)
    settings = load_settings(Path(args.env_file))
    client = CircleClient(settings, timeout=args.timeout)
    room_uuid = _resolve_room_uuid(client, args)
    if not args.execute:
        preflight = {
            "success": True,
            "dry_run": True,
            "operation": "update_chat_message",
            "chat_room_uuid": room_uuid,
            "message_id": args.message_id,
            "text": preview,
            "mentions": mention_count,
            "csrf_present": bool(settings.csrf_token),
        }
        print(json.dumps(preflight, ensure_ascii=False, indent=2) if args.json else format_mutation_dryrun(preflight))
        return
    result = client.update_chat_message(room_uuid, args.message_id, rich_text_body=rich_text_body)
    payload = {
        "success": True,
        "dry_run": False,
        "message": result,
        "chat_room_uuid": room_uuid,
        "message_id": args.message_id,
    }
    if args.json:
        _print_json(payload)
    else:
        print(format_mutation_result(payload, "update-chat-message"))


def cmd_search_mentions(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    results = CircleClient(settings, timeout=args.timeout).search_mentions(
        args.query,
        per_page=args.per_page,
    )
    if args.json:
        _print_json(results)
    else:
        print(format_mentions_table(results))


def cmd_mention_sgids(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    client = CircleClient(settings, timeout=args.timeout)
    room_uuid = _resolve_room_uuid(client, args)
    mapping = client.mention_sgids_in_room(
        room_uuid,
        previous_per_page=args.previous_per_page,
        threads_per_page=args.threads_per_page,
    )
    if args.json:
        _print_json(mapping)
        return
    if not mapping:
        print("no mentions found in the fetched window; try `search-mentions --query <name>`")
        return
    print(format_mention_sgids_table(mapping))


# ---- course admin: sections, draft lessons, lesson editor (see skills/references/course_lessons.md) ----


def _confirm(args: argparse.Namespace, token: str) -> None:
    if args.execute and args.confirm != token:
        raise ValueError(f"Live execution requires --confirm {token}")


def _emit(args: argparse.Namespace, payload: dict) -> None:
    if args.json:
        _print_json(payload)
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))


def cmd_course_sections(args: argparse.Namespace) -> None:
    settings = load_settings(Path(args.env_file))
    sections = CircleClient(settings, timeout=args.timeout).list_course_sections(args.space_id)
    if args.json:
        _print_json({"success": True, "space_id": args.space_id, "sections": sections})
        return
    for section in sections:
        lessons = section.get("lessons") or []
        print(f"{section.get('id')}  {section.get('name')}  ({len(lessons)} lessons)")
        for lesson in lessons:
            print(f"    {lesson.get('id')}  {lesson.get('status', ''):9}  {lesson.get('name')}")


def cmd_create_section(args: argparse.Namespace) -> None:
    _confirm(args, "CREATE-SECTION")
    name = check_section_name(args.name)
    client = CircleClient(load_settings(Path(args.env_file)), timeout=args.timeout)
    if not args.execute:
        _emit(args, {"success": True, "dry_run": True, "operation": "create_section",
                     "space_id": args.space_id, "name": name, "chars": len(name)})
        return
    result = client.create_course_section(args.space_id, name)
    _emit(args, {"success": True, "dry_run": False, "section_id": result.get("id"), "name": result.get("name")})


def cmd_rename_section(args: argparse.Namespace) -> None:
    _confirm(args, "RENAME-SECTION")
    name = check_section_name(args.name)
    client = CircleClient(load_settings(Path(args.env_file)), timeout=args.timeout)
    if not args.execute:
        _emit(args, {"success": True, "dry_run": True, "operation": "rename_section", "space_id": args.space_id,
                     "section_id": args.section_id, "name": name, "chars": len(name)})
        return
    client.rename_course_section(args.space_id, args.section_id, name)
    _emit(args, {"success": True, "dry_run": False, "section_id": args.section_id, "name": name})


def cmd_create_lesson(args: argparse.Namespace) -> None:
    _confirm(args, "CREATE-LESSON")
    name = args.name or load_manifest(args.manifest)["title"]
    client = CircleClient(load_settings(Path(args.env_file)), timeout=args.timeout)
    if not args.execute:
        _emit(args, {"success": True, "dry_run": True, "operation": "create_lesson", "space_id": args.space_id,
                     "section_id": args.section_id, "name": name, "status": "draft"})
        return
    result = client.create_course_lesson(args.space_id, args.section_id, name)
    _emit(args, {"success": True, "dry_run": False, "lesson_id": result.get("id"), "status": result.get("status"),
                 "name": result.get("name")})


def _browser_session(args: argparse.Namespace):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise ValueError("this command needs the browser extra: uv pip install -e '.[browser]'") from exc
    settings = load_settings(Path(args.env_file))
    return sync_playwright, settings, urlsplit(settings.base_url).hostname or ""


def cmd_fill_lesson(args: argparse.Namespace) -> None:
    _confirm(args, "FILL-LESSON")
    manifest = load_manifest(args.manifest)
    plan = {"operation": "fill_lesson", "space_id": args.space_id, "lesson_id": args.lesson_id,
            "title": manifest["title"], **manifest_summary(manifest), "thumbnail": args.thumbnail,
            "save": not args.no_save, "cdp": args.cdp}
    if not args.execute:
        _emit(args, {"success": True, "dry_run": True, **plan})
        return
    sync_playwright, settings, host = _browser_session(args)
    client = CircleClient(settings, timeout=args.timeout)
    cache = UploadCache(Path(args.upload_cache))
    blobs = {}
    for item in manifest["items"]:
        if "media" in item and item["media"] not in blobs:
            blobs[item["media"]], uploaded = cache.get_or_upload(item["media"], client.upload_image)
            if uploaded:
                print(f"uploaded {Path(item['media']).name}", file=sys.stderr)
    parts = build_parts(manifest, blobs)
    with sync_playwright() as p:
        _browser, page = connect_page(p, args.cdp, host)
        result = fill_lesson(
            page, url=editor_url(settings.base_url, args.space_id, args.lesson_id), lesson_id=args.lesson_id,
            title=manifest["title"], parts=parts, expected_media=sum(1 for i in manifest["items"] if "media" in i),
            thumbnail=args.thumbnail, save=not args.no_save, allow_published=args.allow_published)
    _emit(args, {"success": True, "dry_run": False, **plan, **result})


def cmd_lesson_featured_video(args: argparse.Namespace) -> None:
    _confirm(args, "LESSON-FEATURED-VIDEO")
    plan = {"operation": "lesson_featured_video", "space_id": args.space_id, "lesson_id": args.lesson_id,
            "video": args.video, "cdp": args.cdp}
    if not Path(args.video).is_file():
        raise ValueError(f"video not found: {args.video}")
    if not args.execute:
        _emit(args, {"success": True, "dry_run": True, **plan})
        return
    sync_playwright, settings, host = _browser_session(args)
    with sync_playwright() as p:
        browser, page = connect_page(p, args.cdp, host)
        result = upload_featured_video(page, browser, url=editor_url(settings.base_url, args.space_id, args.lesson_id),
                                       lesson_id=args.lesson_id, video=args.video, allow_published=args.allow_published,
                                       log=lambda m: print(m, file=sys.stderr))
    _emit(args, {"success": True, "dry_run": False, **plan, **result})


def cmd_lesson_media_settings(args: argparse.Namespace) -> None:
    _confirm(args, "LESSON-MEDIA-SETTINGS")
    chapters = parse_chapters(Path(args.chapters).read_text()) if args.chapters else None
    if not (args.vtt or chapters or args.video_thumbnail):
        raise ValueError("nothing to set: pass --vtt, --chapters and/or --video-thumbnail")
    if args.vtt:
        check_transcript(args.vtt)
    plan = {"operation": "lesson_media_settings", "space_id": args.space_id, "lesson_id": args.lesson_id,
            "vtt": args.vtt, "chapters": len(chapters or []), "video_thumbnail": args.video_thumbnail, "cdp": args.cdp}
    if not args.execute:
        _emit(args, {"success": True, "dry_run": True, **plan,
                     "chapter_list": [f"{mmss(s)} {t}" for s, t in chapters or []]})
        return
    sync_playwright, settings, host = _browser_session(args)
    with sync_playwright() as p:
        _browser, page = connect_page(p, args.cdp, host)
        result = set_media_settings(page, url=editor_url(settings.base_url, args.space_id, args.lesson_id),
                                    vtt=args.vtt, chapters=chapters, video_thumbnail=args.video_thumbnail,
                                    allow_published=args.allow_published, log=lambda m: print(m, file=sys.stderr))
    _emit(args, {"success": True, "dry_run": False, **plan, **result})


def _post_path(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme != "https" or not re.fullmatch(r"/c/[\w-]+/[\w-]+/?", parts.path or ""):
        raise ValueError("--url must be an https post URL like https://<community>/c/<space>/<post-slug>")
    return parts.path.rstrip("/")


def cmd_post_media_settings(args: argparse.Namespace) -> None:
    _confirm(args, "POST-MEDIA-SETTINGS")
    path = _post_path(args.url)
    chapters = parse_chapters(Path(args.chapters).read_text()) if args.chapters else None
    if not (args.vtt or chapters or args.video_thumbnail):
        raise ValueError("nothing to set: pass --vtt, --chapters and/or --video-thumbnail")
    if args.vtt:
        check_transcript(args.vtt)
    plan = {"operation": "post_media_settings", "post_path": path, "vtt": args.vtt,
            "chapters": len(chapters or []), "video_thumbnail": args.video_thumbnail, "cdp": args.cdp}
    if not args.execute:
        _emit(args, {"success": True, "dry_run": True, **plan,
                     "chapter_list": [f"{mmss(s)} {t}" for s, t in chapters or []]})
        return
    sync_playwright, settings, host = _browser_session(args)
    if (urlsplit(args.url).hostname or "") != host:
        raise ValueError(f"--url must be on the configured community host {host}")
    with sync_playwright() as p:
        _browser, page = connect_page(p, args.cdp, host)
        result = set_media_settings(page, url=f"{settings.base_url}{path}", vtt=args.vtt, chapters=chapters,
                                    video_thumbnail=args.video_thumbnail, target="post",
                                    log=lambda m: print(m, file=sys.stderr))
    _emit(args, {"success": True, "dry_run": False, **plan, **result})


def _add_course_admin_parsers(subparsers) -> None:
    def live(parser, token: str) -> None:
        parser.add_argument("--execute", action="store_true", help="Perform the write (default: dry run)")
        parser.add_argument("--confirm", help=f"Must be {token} with --execute")
        parser.add_argument("--timeout", type=float, default=30)

    def browser(parser) -> None:
        parser.add_argument("--cdp", default="http://127.0.0.1:9333",
                            help="CDP endpoint of a Chrome started with open-browser")
        parser.add_argument("--allow-published", action="store_true",
                            help="Also edit a lesson that is already published (needs explicit approval)")

    p = subparsers.add_parser("course-sections", help="List every section and lesson of a course, drafts included")
    p.add_argument("-s", "--space-id", type=int, required=True)
    p.add_argument("--timeout", type=float, default=30)
    p.set_defaults(handler=cmd_course_sections)

    p = subparsers.add_parser("create-section", help="Append a course section (dry-run by default)")
    p.add_argument("-s", "--space-id", type=int, required=True)
    p.add_argument("--name", required=True)
    live(p, "CREATE-SECTION")
    p.set_defaults(handler=cmd_create_section)

    p = subparsers.add_parser("rename-section", help="Rename a course section (dry-run by default)")
    p.add_argument("-s", "--space-id", type=int, required=True)
    p.add_argument("--section-id", type=int, required=True)
    p.add_argument("--name", required=True)
    live(p, "RENAME-SECTION")
    p.set_defaults(handler=cmd_rename_section)

    p = subparsers.add_parser("create-lesson", help="Append a draft lesson to a section (dry-run by default)")
    p.add_argument("-s", "--space-id", type=int, required=True)
    p.add_argument("--section-id", type=int, required=True)
    name = p.add_mutually_exclusive_group(required=True)
    name.add_argument("--name")
    name.add_argument("--manifest", help="Take the name from a lesson manifest's title")
    live(p, "CREATE-LESSON")
    p.set_defaults(handler=cmd_create_lesson)

    p = subparsers.add_parser("fill-lesson", help="Fill a draft lesson from a manifest in the visible browser")
    p.add_argument("-s", "--space-id", type=int, required=True)
    p.add_argument("--lesson-id", type=int, required=True)
    p.add_argument("--manifest", required=True, help='JSON {"title", "items": [{"html"} | {"media", "kind", "portrait"}]}')
    p.add_argument("--thumbnail", help="Lesson thumbnail image (1280x720 recommended)")
    p.add_argument("--no-save", action="store_true", help="Fill the editor but do not click Save")
    p.add_argument("--upload-cache", default="data/course_uploads.json", help="Direct-upload cache file")
    browser(p)
    live(p, "FILL-LESSON")
    p.set_defaults(handler=cmd_fill_lesson)

    p = subparsers.add_parser("lesson-featured-video", help="Upload a lesson's featured video and Save")
    p.add_argument("-s", "--space-id", type=int, required=True)
    p.add_argument("--lesson-id", type=int, required=True)
    p.add_argument("--video", required=True)
    browser(p)
    live(p, "LESSON-FEATURED-VIDEO")
    p.set_defaults(handler=cmd_lesson_featured_video)

    p = subparsers.add_parser("lesson-media-settings",
                              help="Custom transcript, chapters and video thumbnail of a lesson's featured video")
    p.add_argument("-s", "--space-id", type=int, required=True)
    p.add_argument("--lesson-id", type=int, required=True)
    p.add_argument("--vtt", help="Custom WebVTT transcript")
    p.add_argument("--chapters", help="Text file, one 'MM:SS Title' per line, first at 00:00")
    p.add_argument("--video-thumbnail", help="Custom thumbnail (poster) image for the video")
    browser(p)
    live(p, "LESSON-MEDIA-SETTINGS")
    p.set_defaults(handler=cmd_lesson_media_settings)

    p = subparsers.add_parser("post-media-settings",
                              help="Custom transcript, chapters and video thumbnail of a published post's video")
    p.add_argument("--url", required=True, help="Post URL: https://<community>/c/<space>/<post-slug>")
    p.add_argument("--vtt", help="Custom WebVTT transcript (& < > in cue text must be escaped)")
    p.add_argument("--chapters", help="Text file, one 'MM:SS Title' per line, first at 00:00")
    p.add_argument("--video-thumbnail", help="Custom thumbnail (poster) image for the video")
    p.add_argument("--cdp", default="http://127.0.0.1:9333", help="CDP endpoint of a Chrome started with open-browser")
    live(p, "POST-MEDIA-SETTINGS")
    p.set_defaults(handler=cmd_post_media_settings)


def cmd_watch_diff(args: argparse.Namespace) -> None:
    from .watch import load_state, scan

    if not args.target.startswith('chat:'):
        raise ValueError('Only chat:<space_id> targets are supported')
    settings = load_settings(Path(args.env_file))
    try:
        result = scan(CircleClient(settings, timeout=args.timeout), source=settings.base_url,
                      member_id=args.member_id,
                      targets=[{'space_id': int(args.target.split(':')[1]),
                                'participant_id': args.participant_id}],
                      state=load_state(Path(args.state)))
    except CircleClientError as exc:
        raise CircleClientError('Chat watch request failed', status_code=exc.status_code) from None
    _print_json(result)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="circle-client",
        description="Unofficial local-first Circle member notification client",
    )
    parser.add_argument("--env-file", default=".env", help="Local credential file")
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output complete raw JSON instead of compact human/AI-friendly text",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    configure = subparsers.add_parser("configure", help="Import browser Copy as cURL")
    sources = configure.add_mutually_exclusive_group(required=True)
    sources.add_argument("--from-clipboard", action="store_true")
    sources.add_argument("--stdin", action="store_true")
    sources.add_argument("--file")
    configure.set_defaults(handler=cmd_configure)

    configure_browser = subparsers.add_parser(
        "configure-browser",
        help="Open a visible browser, let user log in, extract cookies to .env",
    )
    configure_browser.add_argument(
        "--url",
        default="https://app.circle.so",
        help="Circle community URL to navigate to (default: https://app.circle.so)",
    )
    configure_browser.add_argument(
        "--timeout",
        type=positive_int,
        default=300,
        help="Seconds to wait for a signed-in session (default: 300)",
    )
    configure_browser.set_defaults(handler=cmd_configure_browser)

    open_browser = subparsers.add_parser(
        "open-browser",
        help="Open a visible Chrome logged in with the saved session (no Circle writes)",
    )
    open_browser.add_argument("--path", default=None, help="Community-relative path, e.g. /c/example-space")
    open_browser.add_argument("--url", default=None, help="Full HTTPS URL on the community host")
    open_browser.add_argument("--port", type=int, default=9333, help="Chrome remote debugging port")
    open_browser.add_argument(
        "--profile-dir",
        default="data/visible_browser/profile",
        help="Dedicated Chrome user-data-dir (keep it under the gitignored data/)",
    )
    open_browser.add_argument("--chrome", default=None, help="Chrome/Chromium executable path")
    open_browser.add_argument("--settle-ms", type=int, default=3000)
    open_browser.set_defaults(handler=cmd_open_browser)

    auth_status = subparsers.add_parser("auth-status", help="Show masked credential status")
    auth_status.add_argument(
        "--check",
        action="store_true",
        help="Also call the community to verify the cookies are a signed-in session",
    )
    auth_status.set_defaults(handler=cmd_auth_status)

    fetch = subparsers.add_parser("fetch", help="Fetch all notification pages")
    fetch.add_argument("--group", default="inbox")
    fetch.add_argument("--per-page", type=int, default=100)
    fetch.add_argument("--max-pages", type=int, default=500)
    fetch.add_argument(
        "--stop-after-consecutive-read",
        type=int,
        default=100,
        help="Stop at the practical unread frontier; use 0 for a full history scan",
    )
    fetch.add_argument("--timeout", type=float, default=30)
    fetch.add_argument("--output", default="data/notifications.json")
    fetch.set_defaults(handler=cmd_fetch)

    count = subparsers.add_parser("count", help="Read the current new-notification count")
    count.add_argument("--timeout", type=float, default=30)
    count.set_defaults(handler=cmd_count)

    reset_count = subparsers.add_parser(
        "reset-count",
        help="Reset the new-notification badge count; dry-run unless --execute is supplied",
    )
    reset_count.add_argument("--execute", action="store_true")
    reset_count.add_argument("--confirm")
    reset_count.add_argument("--timeout", type=float, default=30)
    reset_count.set_defaults(handler=cmd_reset_count)

    mark_notification_read = subparsers.add_parser(
        "mark-notification-read",
        help="Mark a single notification as read; dry-run unless --execute --confirm MARK-NOTIFICATION-READ",
    )
    mark_notification_read.add_argument("notification_id", type=int)
    mark_notification_read.add_argument("--execute", action="store_true")
    mark_notification_read.add_argument("--confirm")
    mark_notification_read.add_argument("--timeout", type=float, default=30)
    mark_notification_read.set_defaults(handler=cmd_mark_notification_read)

    flagged_content = subparsers.add_parser(
        "get-flagged-content", help="Read one moderation record and its pending post body"
    )
    flagged_content.add_argument("flagged_content_id", type=int)
    flagged_content.add_argument("--timeout", type=float, default=30)
    flagged_content.set_defaults(handler=cmd_get_flagged_content)

    for action in ("approve", "reject"):
        moderation = subparsers.add_parser(
            f"{action}-post", help=f"{action.title()} a flagged Post; offline dry-run by default"
        )
        moderation.add_argument("flagged_content_id", type=int)
        moderation.add_argument("--post-id", type=int, required=True)
        moderation.add_argument("--space-id", type=int, required=True)
        if action == "reject":
            moderation.add_argument("--note")
        moderation.add_argument("--execute", action="store_true")
        moderation.add_argument("--confirm")
        moderation.add_argument("--timeout", type=float, default=30)
        moderation.set_defaults(handler=cmd_moderate_post, moderation_action=action)

    react = subparsers.add_parser(
        "react",
        help="Add an emoji reaction to a chat room message; dry-run unless --execute --confirm REACT",
    )
    react.add_argument("--message-id", type=int, required=True)
    react.add_argument(
        "--emoji",
        help="Semantic emote name (heart, thumb_up, star)",
    )
    react.add_argument("--unicode", dest="unicode_code", help="Raw unicode reaction code (e.g. 2764-fe0f)")
    react.add_argument("--execute", action="store_true")
    react.add_argument("--confirm")
    react.add_argument("--timeout", type=float, default=30)
    react.set_defaults(handler=cmd_react)

    open_notifications = subparsers.add_parser(
        "open-notifications",
        help="Open notification URLs in the browser (dry-run unless --execute)",
    )
    open_notifications.add_argument("--input", default="data/notifications.json")
    open_notifications.add_argument("--category", choices=CATEGORIES, default="lesson_comments")
    open_notifications.add_argument("--interval", type=float, default=3.0)
    open_notifications.add_argument("--order", choices=("newest", "oldest"), default="newest")
    open_notifications.add_argument(
        "--dedupe",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Collapse notifications that point at the same URL (default: on)",
    )
    open_notifications.add_argument(
        "-g",
        "--background",
        action="store_true",
        help="Open tabs in the background instead of stealing focus",
    )
    open_notifications.add_argument(
        "--opener",
        default=None,
        help="URL opener executable (default: auto-detect 'open' or 'xdg-open')",
    )
    open_notifications.add_argument(
        "--execute",
        action="store_true",
        help="Actually open the URLs; without it the command only prints the plan",
    )
    open_notifications.add_argument("--confirm")
    open_notifications.set_defaults(handler=cmd_open_notifications)

    dashboard_cmd = subparsers.add_parser(
        "dashboard",
        help="Run the local one-stop notification dashboard (binds 127.0.0.1)",
    )
    dashboard_cmd.add_argument("--port", type=int, default=8780)
    dashboard_cmd.add_argument("--serve-origin", help="Allow this exact HTTPS origin from a trusted private proxy")
    dashboard_cmd.add_argument("--no-open", action="store_true", help="Do not open a browser window")
    dashboard_cmd.add_argument("--directory", default="data")
    dashboard_cmd.add_argument("--timeout", type=float, default=30)
    dashboard_cmd.set_defaults(handler=cmd_dashboard)

    spaces = subparsers.add_parser("spaces", help="List all visible spaces")
    spaces.add_argument("--timeout", type=float, default=30)
    spaces.set_defaults(handler=cmd_spaces)

    get_space = subparsers.add_parser("get-space", help="Get one space with chat metadata")
    get_space.add_argument("-s", "--space-id", type=int, required=True)
    get_space.add_argument("--timeout", type=float, default=30)
    get_space.set_defaults(handler=cmd_get_space)

    list_posts = subparsers.add_parser("list-posts", help="List posts in a space")
    list_posts.add_argument("-s", "--space-id", type=int, required=True)
    list_posts.add_argument("--page", type=int, default=1)
    list_posts.add_argument("--per-page", type=int, default=24)
    list_posts.add_argument("--full", action="store_true", help="Return full post records (including body)")
    list_posts.add_argument(
        "--with-counts",
        action="store_true",
        help="Fetch per-post comment count (N+1 requests; post-level likes are not available via the member API)",
    )
    list_posts.add_argument("--timeout", type=float, default=30)
    list_posts.set_defaults(handler=cmd_list_posts)

    get_post = subparsers.add_parser("get-post", help="Get a single post by slug with full content")
    get_post.add_argument("-s", "--space-id", type=int, required=True)
    get_post.add_argument("--slug", required=True, help="Post slug (from list-posts)")
    get_post.add_argument("--extract-text", action="store_true",
                          help="Extract plain text from tiptap_body instead of returning raw JSON")
    get_post.add_argument("--timeout", type=float, default=30)
    get_post.set_defaults(handler=cmd_get_post)

    event_attendees = subparsers.add_parser(
        "event-attendees", help="List RSVPs for one event (read-only)"
    )
    event_attendees.add_argument("-s", "--space-id", type=int, required=True)
    event_attendees.add_argument("--slug", required=True)
    event_attendees.add_argument("--role", default="participant")
    event_attendees.add_argument("--page", type=int, default=1)
    event_attendees.add_argument("--per-page", type=int, default=50)
    event_attendees.add_argument("--all", action="store_true", help="Follow pagination until the list ends")
    event_attendees.add_argument("--max-pages", type=int, default=100)
    event_attendees.add_argument("--include-email", action="store_true")
    event_attendees.add_argument("--output")
    event_attendees.add_argument("--timeout", type=float, default=30)
    event_attendees.set_defaults(handler=cmd_event_attendees)

    member_profile = subparsers.add_parser(
        "member-profile", help="Read one member profile and optionally that member's posts"
    )
    member_profile.add_argument("--public-uid", required=True)
    member_profile.add_argument("--posts", type=int, help="Also fetch this many recent posts, body included")
    member_profile.add_argument("--all-posts", action="store_true")
    member_profile.add_argument("--per-page", type=int, default=20)
    member_profile.add_argument("--max-pages", type=int, default=50)
    member_profile.add_argument("--include-email", action="store_true")
    member_profile.add_argument("--output")
    member_profile.add_argument("--timeout", type=float, default=30)
    member_profile.set_defaults(handler=cmd_member_profile)

    create_post = subparsers.add_parser("create-post", help="Create a post (dry-run by default)")
    create_post.add_argument("-s", "--space-id", type=int, required=True)
    create_post.add_argument("--name", required=True)
    create_post.add_argument("--user-id", type=int, required=True)
    create_post.add_argument("--status", default="published")
    create_post.add_argument("--execute", action="store_true")
    create_post.add_argument("--confirm")
    create_post.add_argument("--timeout", type=float, default=30)
    create_post.set_defaults(handler=cmd_create_post)

    update_post = subparsers.add_parser("update-post", help="Update a post (dry-run by default)")
    update_post.add_argument("-s", "--space-id", type=int, required=True)
    update_post.add_argument("--post-id", type=int, required=True)
    update_post.add_argument("--slug", required=True)
    update_post.add_argument("--name", required=True)
    update_post.add_argument("--user-id", type=int, required=True)
    update_post.add_argument("--execute", action="store_true")
    update_post.add_argument("--confirm")
    update_post.add_argument("--timeout", type=float, default=30)
    update_post.set_defaults(handler=cmd_update_post)

    delete_post = subparsers.add_parser("delete-post", help="Delete a post (dry-run by default)")
    delete_post.add_argument("-s", "--space-id", type=int, required=True)
    delete_post.add_argument("--slug", required=True)
    delete_post.add_argument("--execute", action="store_true")
    delete_post.add_argument("--confirm")
    delete_post.add_argument("--timeout", type=float, default=30)
    delete_post.set_defaults(handler=cmd_delete_post)

    reply_post = subparsers.add_parser("reply-post", help="Reply to a post (dry-run by default)")
    reply_post.add_argument("--post-id", type=int, required=True)
    reply_post.add_argument("--text", required=True)
    reply_post.add_argument("--execute", action="store_true")
    reply_post.add_argument("--confirm")
    reply_post.add_argument("--timeout", type=float, default=30)
    reply_post.set_defaults(handler=cmd_reply_post)

    upload_image = subparsers.add_parser("upload-image", help="Upload an image (dry-run by default)")
    upload_image.add_argument("-f", "--file", required=True)
    upload_image.add_argument("--execute", action="store_true")
    upload_image.add_argument("--confirm")
    upload_image.add_argument("--timeout", type=float, default=30)
    upload_image.set_defaults(handler=cmd_upload_image)

    chat_send = subparsers.add_parser("chat-send", help="Send a chat message (dry-run by default)")
    chat_send_room = chat_send.add_mutually_exclusive_group(required=True)
    chat_send_room.add_argument("--room-uuid")
    chat_send_room.add_argument("-s", "--space-id", type=int)
    chat_send.add_argument(
        "--section-id",
        type=int,
        help="With --lesson-id and --space-id, send to that lesson's discussion room",
    )
    chat_send.add_argument(
        "--lesson-id",
        type=int,
        help="With --section-id and --space-id, send to that lesson's discussion room",
    )
    chat_send.add_argument("--participant-id", type=int, required=True)
    chat_send.add_argument("--text", required=True)
    chat_send.add_argument(
        "--mention-sgid",
        action="append",
        default=None,
        help="Server-signed mention sgid from search-mentions; repeat to mention more than one member",
    )
    chat_send.add_argument("--parent-message-id", type=int, default=None)
    chat_send.add_argument("--execute", action="store_true")
    chat_send.add_argument("--confirm")
    chat_send.add_argument("--timeout", type=float, default=30)
    chat_send.set_defaults(handler=cmd_chat_send)

    update_chat = subparsers.add_parser(
        "update-chat-message",
        help="Edit a chat message body (dry-run by default)",
    )
    update_chat_room = update_chat.add_mutually_exclusive_group(required=True)
    update_chat_room.add_argument("--room-uuid")
    update_chat_room.add_argument("-s", "--space-id", type=int)
    update_chat.add_argument(
        "--section-id",
        type=int,
        help="With --lesson-id and --space-id, edit a message in that lesson's discussion room",
    )
    update_chat.add_argument(
        "--lesson-id",
        type=int,
        help="With --section-id and --space-id, edit a message in that lesson's discussion room",
    )
    update_chat.add_argument("--message-id", type=int, required=True)
    update_chat_body = update_chat.add_mutually_exclusive_group(required=True)
    update_chat_body.add_argument("--text", help="Plain text body; may contain newlines")
    update_chat_body.add_argument("--tiptap-file", help="JSON file containing a rich_text_body object")
    update_chat_body.add_argument("--tiptap-json", help="rich_text_body object as a JSON string")
    update_chat.add_argument(
        "--mention-sgid",
        action="append",
        default=None,
        help="Server-signed mention sgid; only valid with --text",
    )
    update_chat.add_argument("--execute", action="store_true")
    update_chat.add_argument("--confirm")
    update_chat.add_argument("--timeout", type=float, default=30)
    update_chat.set_defaults(handler=cmd_update_chat_message)

    search_mentions = subparsers.add_parser(
        "search-mentions",
        help="Search mentionable members and their server-signed sgids",
    )
    search_mentions.add_argument("--query", required=True)
    search_mentions.add_argument("--per-page", type=int, default=20)
    search_mentions.add_argument("--timeout", type=float, default=30)
    search_mentions.set_defaults(handler=cmd_search_mentions)

    mention_sgids = subparsers.add_parser(
        "mention-sgids",
        help=(
            "Aggregate sgids mentioned in a room, then "
            "chat-send --mention-sgid <sgid> --parent-message-id <root-id>"
        ),
        description=(
            "Read-only aggregate of members mentioned in the fetched room window. "
            "A message includes sgids of people who were mentioned, not the author's own sgid. "
            "Typical flow: mention-sgids to get an sgid, then "
            "chat-send --mention-sgid <sgid> --parent-message-id <root-id>. "
            "Includes one reply page per root with replies_count > 0."
        ),
    )
    mention_sgids_room = mention_sgids.add_mutually_exclusive_group(required=True)
    mention_sgids_room.add_argument("--room-uuid")
    mention_sgids_room.add_argument("-s", "--space-id", type=int)
    mention_sgids.add_argument(
        "--section-id",
        type=int,
        help="With --lesson-id and --space-id, read that lesson's discussion room",
    )
    mention_sgids.add_argument(
        "--lesson-id",
        type=int,
        help="With --section-id and --space-id, read that lesson's discussion room",
    )
    mention_sgids.add_argument("--previous-per-page", type=int, default=50)
    mention_sgids.add_argument("--threads-per-page", type=int, default=50)
    mention_sgids.add_argument("--timeout", type=float, default=30)
    mention_sgids.set_defaults(handler=cmd_mention_sgids)

    list_chat = subparsers.add_parser("list-chat-messages", help="List messages in a chat room")
    list_chat_room = list_chat.add_mutually_exclusive_group(required=True)
    list_chat_room.add_argument("--room-uuid")
    list_chat_room.add_argument("--space-id", type=int)
    list_chat.add_argument("--cursor", type=int, default=None, help="Numeric message id cursor")
    list_chat.add_argument("--direction", choices=("previous", "next"), default="previous")
    list_chat.add_argument("--previous-per-page", type=int, default=50, help="Number of older messages to fetch")
    list_chat.add_argument("--next-per-page", type=int, default=0, help="Number of newer messages to fetch")
    list_chat.add_argument("--timeout", type=float, default=30)
    list_chat.set_defaults(handler=cmd_list_chat_messages)

    list_replies = subparsers.add_parser("list-chat-replies", help="List thread replies for a message")
    list_replies_room = list_replies.add_mutually_exclusive_group(required=True)
    list_replies_room.add_argument("--room-uuid")
    list_replies_room.add_argument("--space-id", type=int)
    list_replies.add_argument("--parent-message-id", type=int, required=True)
    list_replies.add_argument("--cursor", type=int, default=None, help="Numeric message id cursor")
    list_replies.add_argument("--direction", choices=("previous", "next"), default="next")
    list_replies.add_argument("--previous-per-page", type=int, default=0)
    list_replies.add_argument("--next-per-page", type=int, default=50)
    list_replies.add_argument("--timeout", type=float, default=30)
    list_replies.set_defaults(handler=cmd_list_chat_replies)

    unreplied = subparsers.add_parser("unreplied", help="List root messages not replied to by a member")
    unreplied_room = unreplied.add_mutually_exclusive_group(required=True)
    unreplied_room.add_argument("--room-uuid")
    unreplied_room.add_argument("--space-id", type=int)
    unreplied.add_argument("--member-id", type=int, required=True)
    unreplied.add_argument("--limit", type=int, default=50)
    unreplied.add_argument("--timeout", type=float, default=30)
    unreplied.set_defaults(handler=cmd_unreplied)

    course_lessons = subparsers.add_parser(
        "course-lessons", help="List sections and lessons of a course space"
    )
    course_lessons.add_argument("-s", "--space-id", type=int, required=True)
    course_lessons.add_argument("--timeout", type=float, default=30)
    course_lessons.set_defaults(handler=cmd_course_lessons)

    course_lesson = subparsers.add_parser(
        "course-lesson", help="Get one course lesson with full content"
    )
    course_lesson.add_argument("-s", "--space-id", type=int, required=True)
    course_lesson.add_argument("--section-id", type=int, required=True)
    course_lesson.add_argument("--lesson-id", type=int, required=True)
    course_lesson.add_argument("--timeout", type=float, default=30)
    course_lesson.set_defaults(handler=cmd_course_lesson)

    lesson_comments = subparsers.add_parser(
        "lesson-comments", help="List lesson discussion comments (newest first)"
    )
    lesson_comments.add_argument("-s", "--space-id", type=int, required=True)
    lesson_comments.add_argument("--section-id", type=int, required=True)
    lesson_comments.add_argument("--lesson-id", type=int, required=True)
    lesson_comments.add_argument("--cursor", type=int, default=None, help="Numeric message id cursor")
    lesson_comments.add_argument("--direction", choices=("previous", "next"), default="previous")
    lesson_comments.add_argument("--previous-per-page", type=int, default=20, help="Number of older messages to fetch")
    lesson_comments.add_argument("--next-per-page", type=int, default=0, help="Number of newer messages to fetch")
    lesson_comments.add_argument("--threads-per-page", type=int, default=50)
    lesson_comments.add_argument(
        "--focus",
        type=int,
        default=None,
        help="只输出包含该消息的线程（root id 或已抓回复命中都算）",  # noqa: RUF001
    )
    lesson_comments.add_argument("--timeout", type=float, default=30)
    lesson_comments.set_defaults(handler=cmd_lesson_comments)

    watch = subparsers.add_parser('watch-diff', help='Compute chat changes without advancing local state')
    watch.add_argument('--target', required=True, help='chat:<space_id>')
    watch.add_argument('--member-id', required=True, type=int)
    watch.add_argument('--participant-id', required=True, type=int, help='Verified per-room member participant id')
    watch.add_argument('--state', default='data/watch_state.json')
    watch.add_argument('--timeout', type=float, default=30)
    watch.set_defaults(handler=cmd_watch_diff)

    _add_course_admin_parsers(subparsers)

    from .catalog import COUPON_STATUSES, PAYWALL_STATUSES, PAYWALL_TYPES

    for resource in ("paywalls", "coupons"):
        group = subparsers.add_parser(resource, help=f"Read existing {resource} configuration")
        actions = group.add_subparsers(dest="catalog_action", required=True)
        listing = actions.add_parser("list", help="Read the observed array; completeness is unknown")
        listing.add_argument("--status", action="append",
                             choices=PAYWALL_STATUSES if resource == "paywalls" else COUPON_STATUSES,
                             help="Repeat to select statuses; default includes all")
        if resource == "paywalls":
            listing.add_argument("--type", action="append", choices=PAYWALL_TYPES,
                                 help="Repeat to select types; default includes space and event")
        detail = actions.add_parser("get", help="Read an exact numeric id")
        detail.add_argument("id", type=int)
        for action_parser in (listing, detail):
            action_parser.add_argument("--output", help="Write private JSON (mode 0600)")
            action_parser.add_argument("--timeout", type=float, default=30)
            action_parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
            action_parser.add_argument("--env-file", default=argparse.SUPPRESS)
            action_parser.set_defaults(handler=cmd_catalog)

    usage = subparsers.add_parser("api-usage", help="Read Developer API usage counters as JSON")
    usage.add_argument("--db", help="Append a successful snapshot to this private SQLite file")
    usage.add_argument("--timeout", type=float, default=10, help="HTTP timeout per request in seconds")
    usage.set_defaults(handler=cmd_api_usage)
    alert = subparsers.add_parser("api-usage-alert", help="Evaluate saved API usage for spikes")
    alert.add_argument("--db", required=True)
    alert.add_argument("--origin", required=True, help="Exact community origin in the snapshot database")
    alert.add_argument("--hour-threshold", type=int, default=5000)
    alert.add_argument("--day-threshold", type=int, default=10000)
    alert.add_argument("--notify-command", type=Path, help="Run a local executable with alert JSON on stdin")
    alert.set_defaults(handler=cmd_usage_alert)

    # Accept global flags after a subcommand too, matching the documented examples.
    for subparser in subparsers.choices.values():
        subparser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        subparser.add_argument("--env-file", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    return parser


def cmd_api_usage(args: argparse.Namespace) -> None:
    import sqlite3

    from .api_usage import fetch_usage, save_snapshot

    path = Path(args.db) if args.db else None
    if path and (not path.parent.is_dir() or path.is_symlink() or (path.exists() and not path.is_file())):
        raise ValueError("API usage SQLite destination must be a regular file in an existing private directory")
    result = fetch_usage(load_settings(Path(args.env_file)), timeout=args.timeout)
    if path:
        try:
            save_snapshot(path, result)
        except sqlite3.Error:
            raise CircleClientError("Could not save Circle API usage to SQLite") from None
    _print_json(result)


def cmd_usage_alert(args: argparse.Namespace) -> None:
    import sqlite3

    from .usage_alert import check_alert

    if min(args.hour_threshold, args.day_threshold) <= 0:
        raise ValueError("Usage alert thresholds must be positive")
    try:
        _print_json(check_alert(Path(args.db), args.origin, args.notify_command,
                                args.hour_threshold, args.day_threshold))
    except sqlite3.Error:
        raise CircleClientError("Could not evaluate Circle usage alert SQLite database") from None


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.handler(args)
    except (
        ConfigurationError,
        CircleClientError,
        ValueError,
        OSError,
        json.JSONDecodeError,
    ) as exc:
        error = _safe_error_message(str(exc))
        payload = {"success": False, "error": error, "error_type": type(exc).__name__}
        if isinstance(exc, CircleClientError) and exc.status_code is not None:
            payload["status_code"] = exc.status_code
        if args.json:
            print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
        else:
            print(f"Error: {error}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
