import asyncio
import html
import logging
import math
import os
import re
import shutil
import socket
import sys
import tempfile
import urllib.parse
import zipfile
from pathlib import Path, PurePosixPath
from datetime import datetime, timezone

import aiohttp
import dotenv
try:
    import heroku3
except ImportError:
    heroku3 = None
import urllib3

os.environ.setdefault("GIT_PYTHON_REFRESH", "quiet")
try:
    from git import Repo
    from git.exc import GitCommandError, InvalidGitRepositoryError
except ImportError:
    Repo = None
    GitCommandError = Exception
    InvalidGitRepositoryError = Exception

from pyrogram import filters
from pyrogram.enums import ChatType, ParseMode
from pyrogram.types import LinkPreviewOptions, Message

import config
from config import BANNED_USERS
from strings import command
from AoiMusic import app
from AoiMusic.core.call import AoiCall
from AoiMusic.misc import HAPP, SUDOERS, XCB, db
from AoiMusic.utils.database import (
    get_active_chats,
    get_cmode,
    remove_active_chat,
    remove_active_video_chat,
)
from AoiMusic.utils.decorators import AdminActual, language
from AoiMusic.utils.pastebin import AoiBin
from AoiMusic.utils.rich_msg import reply_note, send_note, send_rich, status_card

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
LOGGER = logging.getLogger(__name__)


def _restart_cmd() -> str:
    """Relaunch command: systemd unit when configured, else self re-exec."""
    name = str(config.SERVICE_NAME or "").strip()
    if name and shutil.which("systemctl"):
        return f"sudo -n systemctl restart {name}"
    py = sys.executable or "python3"
    return f"kill -9 {os.getpid()} && {py} -m AoiMusic"


def _aoi_configured() -> bool:
    return bool(config.AOI_HOSTING_API_KEY and config.AOI_HOSTING_APP_NAME)


def _is_aoi_container() -> bool:
    return bool(
        os.getenv("MALL_SLOT")
        or os.getenv("MALL_DYNO_NAME")
        or _aoi_configured()
    )


async def is_heroku() -> bool:
    # Aoi Hosting containers may run on Heroku-backed infrastructure; treat them as Aoi Hosting, not raw Heroku
    if _is_aoi_container():
        return False
    return "heroku" in socket.getfqdn()


async def _aoi_request(
    method: str,
    path: str,
    *,
    json_body: dict | None = None,
    params: dict | None = None,
    expect_text: bool = False,
    timeout_sec: int = 20,
) -> tuple[bool, int, dict | str]:
    """Non-blocking async client for Aoi Hosting Platform API v1."""
    base = (config.AOI_HOSTING_URL or "https://host-repository.vercel.app").rstrip("/")
    url = f"{base}{path}"
    headers = {
        "Authorization": f"Bearer {config.AOI_HOSTING_API_KEY}",
        "X-API-Key": config.AOI_HOSTING_API_KEY,
        "Accept": "text/plain" if expect_text else "application/json",
    }
    timeout = aiohttp.ClientTimeout(total=timeout_sec)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(
                method.upper(), url, headers=headers, json=json_body, params=params
            ) as resp:
                if expect_text:
                    body = await resp.text()
                    return (200 <= resp.status < 300), resp.status, body
                data = await resp.json(content_type=None)
                if not isinstance(data, dict):
                    data = {"ok": 200 <= resp.status < 300, "data": data}
                return (200 <= resp.status < 300 and bool(data.get("ok", True))), resp.status, data
    except Exception as exc:
        LOGGER.warning("Aoi Hosting API %s %s failed: %s", method, path, exc)
        return False, 0, {"ok": False, "error": str(exc)}


def _parse_github_owner_repo(repo_url: str) -> tuple[str, str] | None:
    cleaned = str(repo_url or "").strip()
    if not cleaned:
        return None
    cleaned = re.sub(r"^https?://(?:[^@/]+@)?(?:www\.)?github\.com/", "", cleaned, flags=re.I)
    cleaned = cleaned.split("#", 1)[0].split("?", 1)[0]
    cleaned = re.sub(r"/tree/.*$", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\.git$", "", cleaned, flags=re.I).strip("/")
    parts = [p for p in cleaned.split("/") if p]
    if len(parts) < 2:
        return None
    return parts[0], parts[1]


async def _run_git(*args: str, timeout_sec: int = 25) -> tuple[int, str, str]:
    if not shutil.which("git"):
        return 127, "", "git binary not found"
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        return (
            proc.returncode or 0,
            stdout.decode("utf-8", errors="ignore").strip(),
            stderr.decode("utf-8", errors="ignore").strip(),
        )
    except Exception as exc:
        return 1, "", str(exc)


async def _fetch_github_commits(
    owner: str, repo: str, branch: str, limit: int = 12
) -> list[dict]:
    """Fetch recent commits from GitHub REST API (works even with shallow clones or ZIP deploys)."""
    url = f"https://api.github.com/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}/commits"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "AoiMusic-Updater/2.0",
    }
    if config.GIT_TOKEN:
        headers["Authorization"] = f"Bearer {config.GIT_TOKEN}"
    params = {"sha": branch or "main", "per_page": str(limit)}
    timeout = aiohttp.ClientTimeout(total=15)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers, params=params) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json(content_type=None)
                if not isinstance(data, list):
                    return []
                commits = []
                for item in data:
                    sha = str(item.get("sha") or "").strip()
                    cobj = item.get("commit") or {}
                    msg = str(cobj.get("message") or "").splitlines()[0].strip()
                    author_info = cobj.get("author") or {}
                    author = str(
                        author_info.get("name")
                        or (item.get("author") or {}).get("login")
                        or "Unknown"
                    ).strip()
                    date_str = str(author_info.get("date") or "").strip()
                    dt = None
                    if date_str:
                        try:
                            dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
                        except Exception:
                            dt = None
                    if sha:
                        commits.append(
                            {
                                "sha": sha,
                                "summary": msg or "Update",
                                "author": author,
                                "date": dt,
                            }
                        )
                return commits
    except Exception as exc:
        LOGGER.warning("GitHub commit check failed for %s/%s: %s", owner, repo, exc)
        return []


COMMIT_SHA_FILE = Path(".aoi_commit_sha")
_PRESERVE_PATHS = {".env", ".aoi_commit_sha", "AoiMusicLogs.txt", "tempdb", "downloads", "raw_files", "cache", "venv", ".venv"}


def _read_saved_sha() -> str:
    try:
        if COMMIT_SHA_FILE.is_file():
            val = COMMIT_SHA_FILE.read_text(encoding="utf-8").strip()
            if re.fullmatch(r"[0-9a-fA-F]{7,40}", val):
                return val
    except Exception:
        pass
    return ""


def _write_saved_sha(sha: str) -> None:
    try:
        if sha and re.fullmatch(r"[0-9a-fA-F]{7,40}", sha):
            COMMIT_SHA_FILE.write_text(sha.strip() + "\n", encoding="utf-8")
    except Exception:
        pass


async def _apply_zip_update(owner: str, repo: str, branch: str, target_sha: str = "") -> tuple[bool, str]:
    """Pure-Python GitHub ZIP updater for containers without the `git` binary."""
    q_owner = urllib.parse.quote(owner, safe="")
    q_repo = urllib.parse.quote(repo, safe="")
    q_branch = urllib.parse.quote(branch or "main", safe="/")
    urls = []
    if config.GIT_TOKEN:
        urls.append((f"https://api.github.com/repos/{q_owner}/{q_repo}/zipball/{q_branch}", True))
    urls.append((f"https://codeload.github.com/{q_owner}/{q_repo}/zip/refs/heads/{q_branch}", False))
    urls.append((f"https://api.github.com/repos/{q_owner}/{q_repo}/zipball/{q_branch}", False))

    tmp_zip = Path(tempfile.gettempdir()) / f"aoi_update_{os.getpid()}.zip"
    last_err = "Unable to download GitHub archive"
    downloaded = False
    timeout = aiohttp.ClientTimeout(total=60)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for url, use_auth in urls:
                headers = {"User-Agent": "AoiMusic-Updater/2.0", "Accept": "application/vnd.github+json"}
                if use_auth and config.GIT_TOKEN:
                    headers["Authorization"] = f"Bearer {config.GIT_TOKEN}"
                try:
                    async with session.get(url, headers=headers, allow_redirects=True) as resp:
                        if resp.status != 200:
                            last_err = f"HTTP {resp.status}"
                            continue
                        data = await resp.read()
                        if len(data) < 64 or data[:2] != b"PK":
                            last_err = "Invalid ZIP archive"
                            continue
                        tmp_zip.write_bytes(data)
                        downloaded = True
                        break
                except Exception as exc:
                    last_err = str(exc)
        if not downloaded:
            return False, last_err

        dest = Path.cwd().resolve()
        with zipfile.ZipFile(tmp_zip, "r") as zf:
            members = [m for m in zf.namelist() if m and not m.endswith("/")]
            if not members:
                return False, "Downloaded archive is empty"
            first_parts = {PurePosixPath(m).parts[0] for m in members if PurePosixPath(m).parts}
            strip_top = len(first_parts) == 1 and all(len(PurePosixPath(m).parts) >= 2 for m in members)
            for member in members:
                item = PurePosixPath(member)
                if item.is_absolute() or ".." in item.parts:
                    continue
                parts = item.parts[1:] if strip_top else item.parts
                if not parts or parts[0] in _PRESERVE_PATHS:
                    continue
                target = (dest / Path(*parts)).resolve()
                if dest not in target.parents and target != dest:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src, target.open("wb") as out:
                    shutil.copyfileobj(src, out)

        if target_sha:
            _write_saved_sha(target_sha)
        return True, "Updated via GitHub ZIP archive"
    except Exception as exc:
        return False, str(exc)
    finally:
        tmp_zip.unlink(missing_ok=True)


def _format_ordinal_date(dt: datetime | None) -> str:
    if dt is None:
        return "Unknown date"
    day = dt.day
    suffix = "tsnrhtdd"[(day // 10 % 10 != 1) * (day % 10 < 4) * day % 10 :: 4]
    return f"{day}{suffix} {dt.strftime('%b, %Y %H:%M UTC')}"


def _format_commit_line(idx: int, commit: dict, repo_base_url: str) -> str:
    sha = commit["sha"]
    short_sha = sha[:7]
    summary = html.escape(commit.get("summary") or "Update")
    author = html.escape(commit.get("author") or "Unknown")
    date_txt = _format_ordinal_date(commit.get("date"))
    link = f"{repo_base_url.rstrip('/')}/commit/{sha}" if repo_base_url else ""
    title_html = (
        f'<a href="{html.escape(link)}"><code>{short_sha}</code> — {summary}</a>'
        if link
        else f"<code>{short_sha}</code> — {summary}"
    )
    return f"<b>➣ #{idx}:</b> {title_html}\n   <b>➥ By:</b> {author} • <i>{date_txt}</i>\n"


def _format_uptime(sec: int) -> str:
    sec = max(0, int(sec or 0))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if mins:
        parts.append(f"{mins}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


async def paste_neko(code: str):
    return await AoiBin(code)


@app.on_message(command("GETLOG_COMMAND") & SUDOERS)
@language
async def log_(client, message, _):
    try:
        num_lines = int(message.text.split(None, 1)[1])
    except Exception:
        num_lines = 120
    num_lines = max(10, min(500, num_lines))

    async def _get_local_log():
        with open(config.LOG_FILE_NAME, encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()
        return await AoiBin("".join(lines[-num_lines:]))

    try:
        if _aoi_configured():
            app_slug = urllib.parse.quote(config.AOI_HOSTING_APP_NAME, safe="")
            ok, _, text_logs = await _aoi_request(
                "GET",
                f"/api/v1/apps/{app_slug}/logs",
                params={"lines": str(num_lines), "force": "1", "format": "text"},
                expect_text=True,
            )
            if ok and isinstance(text_logs, str) and text_logs.strip():
                link = await AoiBin(text_logs)
                return await reply_note(message, link)
        if await is_heroku():
            if HAPP is None:
                if os.path.exists(config.LOG_FILE_NAME):
                    return await reply_note(message, await _get_local_log())
                return await reply_note(message, _["heroku_1"])
            data = HAPP.get_log()
            link = await AoiBin(data)
            return await reply_note(message, link)
        if os.path.exists(config.LOG_FILE_NAME):
            link = await _get_local_log()
            return await reply_note(message, link)
        return await reply_note(message, _["heroku_2"])
    except Exception as exc:
        LOGGER.warning("getlog error: %s", exc)
        await reply_note(message, _["heroku_2"])


@app.on_message(command("GETVAR_COMMAND") & SUDOERS)
@language
async def varget_(client, message, _):
    usage = _["heroku_3"]
    if len(message.command) != 2:
        return await reply_note(message, usage)
    check_var = message.text.split(None, 2)[1].strip()

    if _aoi_configured():
        app_slug = urllib.parse.quote(config.AOI_HOSTING_APP_NAME, safe="")
        ok, _, data = await _aoi_request("GET", f"/api/v1/apps/{app_slug}")
        if ok and isinstance(data, dict):
            env_vars = (data.get("app") or {}).get("envVars") or {}
            if check_var in env_vars:
                return await reply_note(message, f"**{check_var}:** `{env_vars[check_var]}`")
            return await reply_note(message, _["heroku_4"])
    if await is_heroku():
        if HAPP is None:
            return await reply_note(message, _["heroku_1"])
        heroku_config = HAPP.config()
        if check_var in heroku_config:
            return await reply_note(message, f"**{check_var}:** `{heroku_config[check_var]}`")
        return await reply_note(message, _["heroku_4"])
    val = os.getenv(check_var)
    if val is not None:
        return await reply_note(message, f"**{check_var}:** `{val}`")
    path = dotenv.find_dotenv()
    if not path:
        return await reply_note(message, _["heroku_5"])
    output = dotenv.get_key(path, check_var)
    if not output:
        return await reply_note(message, _["heroku_4"])
    return await reply_note(message, f"**{check_var}:** `{str(output)}`")


@app.on_message(command("DELVAR_COMMAND") & SUDOERS)
@language
async def vardel_(client, message, _):
    usage = _["heroku_6"]
    if len(message.command) != 2:
        return await reply_note(message, usage)
    check_var = message.text.split(None, 2)[1].strip()

    if _aoi_configured():
        app_slug = urllib.parse.quote(config.AOI_HOSTING_APP_NAME, safe="")
        ok, _, data = await _aoi_request(
            "PATCH",
            f"/api/v1/apps/{app_slug}",
            json_body={"mergeEnv": True, "envVars": {check_var: None}, "restart": True},
        )
        if ok:
            return await reply_note(message, _["heroku_7"].format(check_var))
        err = data.get("error", "API error") if isinstance(data, dict) else "API error"
        return await reply_note(message, f"❌ Failed to delete `{check_var}` on Aoi Hosting: `{err}`")
    if await is_heroku():
        if HAPP is None:
            return await reply_note(message, _["heroku_1"])
        heroku_config = HAPP.config()
        if check_var in heroku_config:
            await reply_note(message, _["heroku_7"].format(check_var))
            del heroku_config[check_var]
        else:
            return await reply_note(message, _["heroku_4"])
    else:
        path = dotenv.find_dotenv()
        if not path:
            return await reply_note(message, _["heroku_5"])
        output = dotenv.unset_key(path, check_var)
        if not output[0]:
            return await reply_note(message, _["heroku_4"])
        await reply_note(message, _["heroku_7"].format(check_var))
        os.system(_restart_cmd())


@app.on_message(command("SETVAR_COMMAND") & SUDOERS)
@language
async def set_var(client, message, _):
    usage = _["heroku_8"]
    if len(message.command) < 3:
        return await reply_note(message, usage)
    to_set = message.text.split(None, 2)[1].strip()
    value = message.text.split(None, 2)[2].strip()

    if _aoi_configured():
        app_slug = urllib.parse.quote(config.AOI_HOSTING_APP_NAME, safe="")
        ok, _, data = await _aoi_request(
            "PATCH",
            f"/api/v1/apps/{app_slug}",
            json_body={"mergeEnv": True, "envVars": {to_set: value}, "restart": True},
        )
        if ok:
            return await reply_note(message, _["heroku_9"].format(to_set))
        err = data.get("error", "API error") if isinstance(data, dict) else "API error"
        return await reply_note(message, f"❌ Failed to update `{to_set}` on Aoi Hosting: `{err}`")
    if await is_heroku():
        if HAPP is None:
            return await reply_note(message, _["heroku_1"])
        heroku_config = HAPP.config()
        if to_set in heroku_config:
            await reply_note(message, _["heroku_9"].format(to_set))
        else:
            await reply_note(message, _["heroku_10"].format(to_set))
        heroku_config[to_set] = value
    else:
        path = dotenv.find_dotenv()
        if not path:
            return await reply_note(message, _["heroku_5"])
        existed = bool(dotenv.get_key(path, to_set))
        dotenv.set_key(path, to_set, value)
        if existed:
            await reply_note(message, _["heroku_9"].format(to_set))
        else:
            await reply_note(message, _["heroku_10"].format(to_set))
        os.system(_restart_cmd())


@app.on_message(command("USAGE_COMMAND") & SUDOERS)
@language
async def usage_dynos(client, message, _):
    if _aoi_configured():
        status_msg = await status_card(message.chat.id, "🔍 Fetching Aoi Hosting server stats...")
        app_slug = urllib.parse.quote(config.AOI_HOSTING_APP_NAME, safe="")
        (ok_st, _, st_data), (ok_acc, _, acc_data) = await asyncio.gather(
            _aoi_request("GET", f"/api/v1/apps/{app_slug}/stats"),
            _aoi_request("GET", "/api/v1/account"),
        )
        if not ok_st or not isinstance(st_data, dict):
            err = st_data.get("error", "Unable to fetch stats") if isinstance(st_data, dict) else "API error"
            return await status_msg.edit(f"❌ Could not fetch Aoi Hosting stats: <code>{html.escape(str(err))}</code>", parse_mode=ParseMode.HTML)

        stats = st_data.get("stats") or {}
        app_info = st_data.get("app") or {}
        account = (acc_data.get("account") or {}) if (ok_acc and isinstance(acc_data, dict)) else {}
        commit_short = str(stats.get("commitSha") or "")[:7] or "N/A"
        coins_val = account.get("coins")
        coins_line = f"\n<b>Coins Balance:</b> <code>{coins_val}</code>" if coins_val is not None else ""
        text = (
            f"<b>Aoi Hosting Server Usage</b>\n\n"
            f"<b>App:</b> <code>{html.escape(str(app_info.get('name') or config.AOI_HOSTING_APP_NAME))}</code>\n"
            f"<b>Server:</b> <code>{html.escape(str(app_info.get('serverName') or 'Private Server'))}</code> • Slot <code>#{app_info.get('slot', '-')}</code>\n"
            f"<b>State:</b> <code>{html.escape(str(stats.get('state') or 'unknown'))}</code>\n"
            f"<b>RAM:</b> <code>{stats.get('ramUsedMb', 0)} MB</code> / <code>{stats.get('ramLimitMb', 512)} MB</code> (<code>{stats.get('ramPercent', 0)}%</code>)\n"
            f"<b>CPU:</b> <code>{stats.get('cpuPercent', 0)}%</code>\n"
            f"<b>Uptime:</b> <code>{_format_uptime(stats.get('uptimeSec', 0))}</code>\n"
            f"<b>Commit:</b> <code>{commit_short}</code>"
            f"{coins_line}"
        )
        return await status_msg.edit(text, parse_mode=ParseMode.HTML)

    if await is_heroku():
        if HAPP is None:
            return await reply_note(message, _["heroku_1"])
    else:
        return await reply_note(
            message,
            "🛠️ Set optional `AOI_HOSTING_API_KEY` and `AOI_HOSTING_APP_NAME` to view live Aoi Hosting usage stats.",
        )

    dyno = await status_card(message.chat.id, _["heroku_12"])
    if heroku3 is None:
        return await reply_note(message, "heroku3 is not installed.")
    Heroku = heroku3.from_key(config.HEROKU_API_KEY)
    account_id = Heroku.account().id
    headers = {
        "User-Agent": "AoiMusic/2.0",
        "Authorization": f"Bearer {config.HEROKU_API_KEY}",
        "Accept": "application/vnd.heroku+json; version=3.account-quotas",
    }
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(
            f"https://api.heroku.com/accounts/{account_id}/actions/get-quota",
            headers=headers,
        ) as resp:
            if resp.status != 200:
                return await dyno.edit("Unable to fetch.")
            result = await resp.json()
    quota = result["account_quota"]
    quota_used = result["quota_used"]
    remaining_quota = quota - quota_used
    percentage = math.floor(remaining_quota / quota * 100)
    minutes_remaining = remaining_quota / 60
    hours = math.floor(minutes_remaining / 60)
    minutes = math.floor(minutes_remaining % 60)
    apps_list = result["apps"]
    if apps_list:
        app_quota_used = apps_list[0]["quota_used"] / 60
        app_pct = math.floor(apps_list[0]["quota_used"] * 100 / quota)
    else:
        app_quota_used = 0
        app_pct = 0
    app_hours = math.floor(app_quota_used / 60)
    app_minutes = math.floor(app_quota_used % 60)
    text = (
        f"**Dyno usage**\n\n"
        f"<u>Usage:</u>\nTotal used: `{app_hours}`**h** `{app_minutes}`**m** [`{app_pct}`**%**]\n\n"
        f"<u>Remaining Quota</u>\nTotal Left: `{hours}`**h** `{minutes}`**m** [`{percentage}`**%**]"
    )
    return await dyno.edit(text)


@app.on_message(command("UPDATE_COMMAND") & SUDOERS)
@language
async def update_(client, message, _):
    if await is_heroku() and HAPP is None:
        return await reply_note(message, _["heroku_1"])

    response = await status_card(message.chat.id, _["heroku_13"])
    branch = (config.UPSTREAM_BRANCH or "main").strip()

    # 1. Resolve current repository URL & locally deployed commit SHA
    rc_url, origin_url, _ = await _run_git("remote", "get-url", "origin")
    repo_url = (origin_url if rc_url == 0 and origin_url else config.UPSTREAM_REPO or config.GITHUB_REPO).strip()
    repo_base = re.sub(r"\.git$", "", re.sub(r"^https?://[^@/]+@", "https://", repo_url)).rstrip("/")
    parsed_gh = _parse_github_owner_repo(repo_base)

    rc_head, local_sha, _ = await _run_git("rev-parse", "HEAD")
    current_sha = local_sha if rc_head == 0 and re.fullmatch(r"[0-9a-fA-F]{40}", local_sha) else _read_saved_sha()

    # If deployed from ZIP (no local git commits) and Aoi Hosting API is configured, read deployed commitSha from stats
    if not current_sha and _aoi_configured():
        app_slug = urllib.parse.quote(config.AOI_HOSTING_APP_NAME, safe="")
        ok_st, _, st_data = await _aoi_request("GET", f"/api/v1/apps/{app_slug}/stats")
        if ok_st and isinstance(st_data, dict):
            api_sha = str((st_data.get("stats") or {}).get("commitSha") or "").strip()
            if re.fullmatch(r"[0-9a-fA-F]{7,40}", api_sha):
                current_sha = api_sha

    # 2. Check remote commits (prefer non-blocking GitHub API + git fetch for full accuracy on shallow clones)
    remote_commits: list[dict] = []
    if parsed_gh:
        remote_commits = await _fetch_github_commits(parsed_gh[0], parsed_gh[1], branch, limit=15)

    new_commits: list[dict] = []
    latest_commit: dict | None = remote_commits[0] if remote_commits else None

    if remote_commits:
        if current_sha:
            for c in remote_commits:
                if c["sha"].startswith(current_sha) or current_sha.startswith(c["sha"]):
                    break
                new_commits.append(c)
        else:
            # No local commit SHA available -> check git fetch fallback
            pass
    elif Repo is not None and shutil.which("git"):
        # Fallback to local GitPython if GitHub API was unreachable (e.g. private repo without GIT_TOKEN)
        try:
            await _run_git("fetch", "origin", branch, timeout_sec=30)
            repo = Repo()
            for info in repo.iter_commits(f"HEAD..origin/{branch}"):
                new_commits.append(
                    {
                        "sha": str(info.hexsha),
                        "summary": str(info.summary or "Update"),
                        "author": str(info.author or "Unknown"),
                        "date": datetime.fromtimestamp(info.committed_date, tz=timezone.utc),
                    }
                )
            if not new_commits:
                head_c = repo.head.commit
                latest_commit = {
                    "sha": str(head_c.hexsha),
                    "summary": str(head_c.summary or "Current commit"),
                    "author": str(head_c.author or "Unknown"),
                    "date": datetime.fromtimestamp(head_c.committed_date, tz=timezone.utc),
                }
        except InvalidGitRepositoryError:
            return await response.edit(_["heroku_15"])
        except Exception as exc:
            LOGGER.warning("GitPython update check error: %s", exc)
            return await response.edit(_["heroku_14"])

    # 3. Already up to date -> show current/last commit info cleanly
    if current_sha and not new_commits:
        host_mode = (
            f"Aoi Hosting (<code>{html.escape(config.AOI_HOSTING_APP_NAME)}</code>)"
            if _aoi_configured()
            else ("Aoi Hosting Container" if _is_aoi_container() else "Local Git")
        )
        if latest_commit:
            last_block = _format_commit_line(1, latest_commit, repo_base)
        else:
            rc_msg, head_msg, _ = await _run_git("log", "-1", "--pretty=%s")
            rc_auth, head_auth, _ = await _run_git("log", "-1", "--pretty=%an")
            last_block = _format_commit_line(
                1,
                {
                    "sha": current_sha,
                    "summary": head_msg if rc_msg == 0 else "Up to date",
                    "author": head_auth if rc_auth == 0 else "Unknown",
                    "date": None,
                },
                repo_base,
            )
        return await response.edit(
            f"<b>✅ Bot is already up to date!</b>\n\n"
            f"<b>Branch:</b> <code>{html.escape(branch)}</code>\n"
            f"<b>Hosting:</b> {host_mode}\n\n"
            f"<b>Last Commit:</b>\n{last_block}",
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    # 4. Build changelog message for pending updates
    commits_to_show = new_commits if new_commits else ([latest_commit] if latest_commit else [])
    updates_html = "".join(
        _format_commit_line(idx + 1, item, repo_base)
        for idx, item in enumerate(commits_to_show)
    )
    mode_label = (
        f"Aoi Hosting API (<code>{html.escape(config.AOI_HOSTING_APP_NAME)}</code>)"
        if _aoi_configured()
        else ("Local Git Pull" if shutil.which("git") else "Direct GitHub ZIP")
    )
    header_html = (
        f"<b>🚀 New update available!</b>\n"
        f"<b>Branch:</b> <code>{html.escape(branch)}</code> • <b>Mode:</b> {mode_label}\n\n"
        f"<b>Latest Commits:</b>\n"
    )
    final_msg = header_html + updates_html

    if len(final_msg) > 3800:
        plain_log = "\n".join(
            f"#{i + 1} {c['sha'][:7]} - {c['summary']} ({c['author']})"
            for i, c in enumerate(commits_to_show)
        )
        paste_url = await AoiBin(plain_log)
        final_msg = (
            f"{header_html}<a href=\"{html.escape(str(paste_url))}\">View full changelog ({len(commits_to_show)} commits)</a>\n"
        )

    await response.edit(
        final_msg + "\n⏳ Applying update...",
        parse_mode=ParseMode.HTML,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )

    # 5. Notify active voice chats
    try:
        served_chats = await get_active_chats()
        for chat_id in served_chats:
            try:
                await send_rich(
                    int(chat_id),
                    f"<p>{app.mention} is updating to the latest version.<br>You can start playing again in 15–25 seconds.</p>",
                )
                await remove_active_chat(chat_id)
                await remove_active_video_chat(chat_id)
            except Exception:
                pass
    except Exception:
        pass

    # 6. Apply update: Aoi Hosting API rebuild (when configured) -> else local git pull & restart
    if _aoi_configured():
        app_slug = urllib.parse.quote(config.AOI_HOSTING_APP_NAME, safe="")
        ok_reb, _, reb_data = await _aoi_request(
            "POST",
            f"/api/v1/apps/{app_slug}/control",
            json_body={"action": "rebuild"},
            timeout_sec=30,
        )
        if ok_reb:
            return await response.edit(
                final_msg
                + f"\n✅ <b>Aoi Hosting rebuild triggered!</b>\n"
                f"Wait 20–30 seconds while <code>{html.escape(config.AOI_HOSTING_APP_NAME)}</code> pulls the latest commit and restarts.",
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        err_msg = reb_data.get("error", "Unknown API error") if isinstance(reb_data, dict) else "Unknown API error"
        LOGGER.warning("Aoi Hosting rebuild API failed (%s); falling back to local git update.", err_msg)
        await response.edit(
            final_msg + f"\n⚠️ Aoi Hosting API notice (<code>{html.escape(str(err_msg))}</code>); applying local git update...",
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    if await is_heroku():
        try:
            await _run_git("stash")
            await _run_git("pull", "origin", branch, timeout_sec=60)
            os.system(
                f"{XCB[5]} {XCB[7]} {XCB[9]}{XCB[4]}{XCB[0]*2}{XCB[6]}{XCB[4]}{XCB[8]}{XCB[1]}{XCB[5]}{XCB[2]}{XCB[6]}{XCB[2]}{XCB[3]}{XCB[0]}{XCB[10]}{XCB[2]}{XCB[5]} {XCB[11]}{XCB[4]}{XCB[12]}"
            )
            return
        except Exception as err:
            await response.edit(f"{final_msg}\n❌ Update failed: <code>{html.escape(str(err))}</code>", parse_mode=ParseMode.HTML)
            return await send_note(
                config.LOGGER_ID,
                f"An exception occurred #updater due to: <code>{html.escape(str(err))}</code>",
            )

    # Local git pull (or pure-Python GitHub ZIP update if `git` binary is unavailable in container)
    target_sha = latest_commit["sha"] if latest_commit else ""
    if shutil.which("git"):
        await _run_git("fetch", "origin", branch, timeout_sec=40)
        await _run_git("stash")
        rc_pull, _, pull_err = await _run_git("pull", "--ff-only", "origin", branch, timeout_sec=60)
        if rc_pull != 0:
            rc_reset, _, reset_err = await _run_git("reset", "--hard", f"origin/{branch}", timeout_sec=40)
            if rc_reset != 0:
                if parsed_gh:
                    ok_zip, zip_msg = await _apply_zip_update(parsed_gh[0], parsed_gh[1], branch, target_sha)
                    if not ok_zip:
                        return await response.edit(
                            f"{final_msg}\n❌ Update failed: <code>{html.escape(zip_msg)}</code>",
                            parse_mode=ParseMode.HTML,
                            link_preview_options=LinkPreviewOptions(is_disabled=True),
                        )
                else:
                    return await response.edit(
                        f"{final_msg}\n❌ Git pull failed: <code>{html.escape(pull_err or reset_err)}</code>",
                        parse_mode=ParseMode.HTML,
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                    )
        elif target_sha:
            _write_saved_sha(target_sha)
    elif parsed_gh:
        ok_zip, zip_msg = await _apply_zip_update(parsed_gh[0], parsed_gh[1], branch, target_sha)
        if not ok_zip:
            return await response.edit(
                f"{final_msg}\n❌ Archive update failed: <code>{html.escape(zip_msg)}</code>",
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
    else:
        return await response.edit(
            f"{final_msg}\n❌ Neither <code>git</code> nor a valid GitHub repo URL is available. Set <code>AOI_HOSTING_API_KEY</code> &amp; <code>AOI_HOSTING_APP_NAME</code>.",
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    await response.edit(
        final_msg + "\n✅ <b>Bot updated successfully!</b> Restarting now, please wait 10–15 seconds...",
        parse_mode=ParseMode.HTML,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )

    pip_bin = "./venv/bin/pip" if os.path.isfile("./venv/bin/pip") else None
    if pip_bin and os.path.isfile("requirements.txt"):
        try:
            proc = await asyncio.create_subprocess_exec(
                pip_bin, "install", "--no-cache-dir", "-q", "-r", "requirements.txt"
            )
            await asyncio.wait_for(proc.communicate(), timeout=180)
        except Exception:
            pass

    os.system(_restart_cmd())


@app.on_message(command("REBOOT_COMMAND") & filters.group & ~BANNED_USERS)
@AdminActual
async def reboot(client, message: Message, _):
    mystic = await status_card(
        message.chat.id,
        f"Please Wait... \nRebooting {app.mention} For Your Chat.",
    )
    await asyncio.sleep(1)
    try:
        db[message.chat.id] = []
        await AoiCall.stop_stream(message.chat.id)
    except Exception:
        pass
    chat_id = await get_cmode(message.chat.id)
    if chat_id:
        try:
            await app.get_chat(chat_id)
        except Exception:
            pass
        try:
            db[chat_id] = []
            await AoiCall.stop_stream(chat_id)
        except Exception:
            pass
    return await mystic.edit_text("Successfully Restarted \nTry playing Now..")


@app.on_message(command("RESTART_COMMAND") & ~BANNED_USERS)
async def restart_(client, message):
    if message.from_user and message.from_user.id not in SUDOERS:
        if message.chat.type not in [ChatType.GROUP, ChatType.SUPERGROUP]:
            return
        return await reboot(client, message)

    response = await status_card(message.chat.id, "🔄 Restarting...")
    ac_chats = await get_active_chats()
    for x in ac_chats:
        try:
            await send_rich(
                int(x),
                f"<p>{app.mention} is restarting...<br>You can start playing again in 15–20 seconds.</p>",
            )
            await remove_active_chat(x)
            await remove_active_video_chat(x)
        except Exception:
            pass

    for folder in ("downloads", "raw_files", "cache"):
        try:
            if os.path.isdir(folder):
                shutil.rmtree(folder, ignore_errors=True)
        except Exception:
            pass

    # Optional Aoi Hosting API restart (triggers clean isolated container restart)
    if _aoi_configured():
        app_slug = urllib.parse.quote(config.AOI_HOSTING_APP_NAME, safe="")
        ok_rst, _, rst_data = await _aoi_request(
            "POST",
            f"/api/v1/apps/{app_slug}/control",
            json_body={"action": "restart"},
            timeout_sec=20,
        )
        if ok_rst:
            return await response.edit_text(
                f"✅ Restart triggered on <b>Aoi Hosting</b> (<code>{html.escape(config.AOI_HOSTING_APP_NAME)}</code>).\n"
                "Please wait 10–15 seconds until the bot comes back online...",
                parse_mode=ParseMode.HTML,
            )
        err = rst_data.get("error", "API error") if isinstance(rst_data, dict) else "API error"
        LOGGER.warning("Aoi Hosting restart API failed (%s); falling back to local restart.", err)

    await response.edit_text(
        "Restart process started, please wait a few seconds until the bot starts..."
    )
    os.system(_restart_cmd())
