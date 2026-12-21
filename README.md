# UIT MCP

**Trợ lý học vụ chạy trên máy bạn · Local student-information MCP server**

Kết nối ứng dụng AI hỗ trợ [Model Context Protocol](https://modelcontextprotocol.io/) với UIT Portal, Moodle và lịch sử Zalo cục bộ. Xem lịch học, lịch thi, hạn nộp, thông báo và điểm; tải tài liệu; tìm lại nội dung trao đổi. Không cần dịch vụ trung gian hay tài khoản của tác giả.

Connect an MCP client to your own UIT account and local Zalo history. Runs over **STDIO**, on **Linux, macOS and Windows**, with **Python 3.11+**. Zalo is optional; Portal/Moodle do not require it. Faculty notices are opt-in, not tied to one faculty.

> **Không chính thức / Unofficial.** Dự án cộng đồng sinh viên, không thuộc hoặc được bảo trợ bởi UIT hay Zalo. Giao diện web, SSO và định dạng dữ liệu Zalo có thể thay đổi. Luôn đối chiếu hạn nộp, lịch thi và trạng thái nộp bài trên hệ thống chính thức. Chỉ truy cập tài khoản và dữ liệu bạn có quyền sử dụng.

## Bắt đầu / Quick start

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then obtain this repository as a local checkout. No Bash launcher, system Python packages or hardcoded machine paths required.

```text
cd uit-mcp-public
uv sync --locked
uv run python -m uit_mcp
```

`uv run uit-mcp` is the equivalent console entry point. Server waits for JSON-RPC on stdin; an idle terminal is normal. Connect an MCP client rather than typing chat into that terminal.

For an isolated one-off launch **from this checkout**:

```text
uvx --from . uit-mcp
```

From another directory, replace `.` with the absolute checkout path, quoting spaces. These commands install local source; **no PyPI publication is assumed**. `uv sync` creates a project-local `.venv`; do not copy it across machines.

### Tài khoản / Credentials

Copy `.env.example` to `.env` using your editor. Fill `UIT_USERNAME` and `UIT_PASSWORD` locally; never paste them into an AI conversation or commit them. Launch with:

```text
uv run --env-file .env python -m uit_mcp
```

Server itself reads **process environment only**; it does not automatically load `.env`. `uv --env-file` loads it explicitly. Zalo-only local reads and local ChatGraph queries need no UIT credentials. SSO that requests CAPTCHA, OTP, WebAuthn or another interactive challenge is refused, not bypassed.

## Kết nối ứng dụng / Client configuration

Use an **absolute checkout path** below instead of `CHECKOUT`. On Windows JSON paths can use forward slashes, for example `C:/Projects/uit-mcp-public`. If desktop apps cannot find `uv`, set `command` to its absolute executable path (`uv.exe` on Windows).

A local `.env` keeps credentials out of client config. Protect it using your OS account permissions. Every example clears inherited `PYTHONPATH` so another Python environment cannot shadow the pinned MCP SDK. Restart/reload MCP connections after editing config; do not start a second server on a network port.

### Claude Desktop / Cursor

Merge this block into Claude Desktop's `claude_desktop_config.json`, or Cursor's `.cursor/mcp.json` (project) / `~/.cursor/mcp.json` (user). Claude Desktop's standard config UI is available on macOS/Windows; Linux users can use other MCP clients.

```json
{
  "mcpServers": {
    "uit": {
      "command": "uv",
      "args": ["--directory", "CHECKOUT", "run", "--env-file", "CHECKOUT/.env", "python", "-m", "uit_mcp"],
      "env": {"PYTHONPATH": "", "UIT_MCP_NO_NOTIFY": "1"}
    }
  }
}
```

### VS Code

Project `.vscode/mcp.json` uses `servers`, not `mcpServers`:

```json
{
  "servers": {
    "uit": {
      "type": "stdio",
      "command": "uv",
      "args": ["--directory", "CHECKOUT", "run", "--env-file", "CHECKOUT/.env", "python", "-m", "uit_mcp"],
      "env": {"PYTHONPATH": "", "UIT_MCP_NO_NOTIFY": "1"}
    }
  }
}
```

### Hermes Agent

Prefer its supported CLI rather than editing existing settings:

```text
hermes mcp add uit --command uv --env PYTHONPATH= --env UIT_MCP_NO_NOTIFY=1 --args --directory CHECKOUT run --env-file CHECKOUT/.env python -m uit_mcp
hermes mcp test uit
```

Equivalent `config.yaml` shape (merge, do not replace existing config):

```yaml
mcp_servers:
  uit:
    command: uv
    args: ["--directory", "CHECKOUT", "run", "--env-file", "CHECKOUT/.env", "python", "-m", "uit_mcp"]
    env:
      PYTHONPATH: ""
      UIT_MCP_NO_NOTIFY: "1"
```

Hermes filters subprocess environment variables; explicitly loading `.env` here avoids relying on inherited credentials. See [Hermes MCP docs](https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp).

### OpenCode

Current OpenCode v2 `opencode.json` uses `mcp.servers`:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "uit": {
        "type": "local",
        "command": ["uv", "--directory", "CHECKOUT", "run", "--env-file", "CHECKOUT/.env", "python", "-m", "uit_mcp"],
        "environment": {"PYTHONPATH": "", "UIT_MCP_NO_NOTIFY": "1"}
      }
    }
  }
}
```

For OpenCode v1, put the `uit` object directly under `mcp` and add `"enabled": true`; check your installed version against [OpenCode MCP docs](https://opencode.ai/docs/mcp-servers/).

## 14 công cụ / Tool reference

| Tool | Công dụng / Purpose | Important inputs / behavior |
|---|---|---|
| `uit_overview` | Tổng quan tuần / Weekly summary, clashes | `week`, `include_zalo=false`, `refresh` |
| `uit_tkb` | Thời khóa biểu / Timetable | `start_date`, `weeks=1` (1–26); Monday alignment |
| `uit_exams` | Lịch thi / Exams + XLSX cross-check | `refresh`; warnings when cross-check unavailable |
| `uit_deadlines` | Hạn bài tập, quiz / Assignment and quiz deadlines | `course_id`, `include_submitted=false` |
| `uit_assignment_detail` | Chi tiết bài / Assignment detail and attachment links | `cmid`, `refresh` |
| `uit_notices` | Thông báo / Moodle + Portal + optional faculty feed | `course_id`, `limit=20`, `refresh` |
| `uit_grades` | Bảng điểm / Semester grades | `refresh` |
| `uit_crawl_course` | Tải tài liệu / Download course resources and manifest | `course_id`, `out_dir`, `download_gdrive=false` |
| `uit_submit_assignment` | Xem trước, nộp và kiểm tra / Preview, submit, verify | `cmid`, `files`, `confirm=false`, `replace_existing=false` |
| `uit_zalo_groups` | Nhóm, liên hệ / List or find conversations | `query`, `search_all=true`, `hide_window=true` |
| `uit_zalo_messages` | Lịch sử hội thoại / Conversation history | `group_id` or `contact_query`, `limit`, `since_date`, `keyword`, `decode_images=false` |
| `uit_zalo_search` | Tìm tin nhắn / Search message text across chats | `query`, `limit=30`, `contact_filter` |
| `uit_zalo_sync` | Lập chỉ mục / Incremental local ChatGraph sync | `contacts`, `sync_course_groups=true`, `sync_recent=20` |
| `uit_zalo_query` | Tra cứu ChatGraph / Ranked local evidence search | `query`, `conv_filter`, `since_date`, `sync_first=false` |

Dates use ISO `YYYY-MM-DD`; student schedule/message timestamps use UTC+07:00. A five-minute in-memory cache reduces repeated requests; use `refresh=true` where supported. Read returned warnings instead of treating missing data as proof that no deadline/exam exists.

Examples / Ví dụ:

- “Tuần tới có lịch học trùng lịch thi không?” / “Show next week's timetable and conflicts.”
- “Tìm thông báo mới của CS101, chưa tải tài liệu.” / “Find CS101 notices without downloading files.”
- “Xem trước nộp bài, chưa xác nhận.” / “Preview assignment submission; do not confirm.”
- “Tìm trao đổi về báo cáo trong Zalo, không mở cửa sổ.” / “Search local Zalo history without opening a chat.”

## Kiến trúc / Architecture

```text
MCP client (Claude / Cursor / VS Code / Hermes / OpenCode)
  STDIO JSON-RPC
    server.py: 14 tools, lazy clients, lifecycle
      auth.py: HTTPS allowlist, SSO, private cookies
      portal.py: timetable / exams / grades / public notices
      moodle.py: deadlines / resources / guarded submissions
      zalo_local.py: read-only local Zalo SQLite (primary)
      zalo_graph.py: private derived SQLite + FTS5 evidence index
      zalo.py: optional loopback CDP fallback / image decoding
      platform.py: native paths / POSIX modes / notifications / ffmpeg
```

No HTTP listener or background service is started. Portal/Moodle requests go directly to UIT over HTTPS. Faculty notices use a separate cookie-free HTTP client. Zalo local queries never write the original Zalo databases; ChatGraph writes only its own derived index. The server does not call an LLM, but **your MCP client may send returned grades, files and messages to its model provider**. Check that provider's retention and privacy settings.

## Cấu hình / Environment variables

Empty path values use defaults; absolute paths are recommended. Set overrides when your Zalo installation uses another profile directory.

| Variable | Default / Meaning |
|---|---|
| `UIT_USERNAME` | UIT SSO username; required for authenticated UIT tools |
| `UIT_PASSWORD` | UIT SSO password; environment only, not persisted by server |
| `UIT_MCP_CACHE_DIR` | Windows `%LOCALAPPDATA%/uit-mcp`; macOS `~/Library/Caches/uit-mcp`; Linux `~/.cache/uit-mcp` |
| `UIT_COURSES_DIR` | `~/UIT_Courses`; course downloads go into course-code subdirectories |
| `ZALO_DATA_DIR` | Override local Zalo root; native probes listed below |
| `UIT_FFMPEG_PATH` | Existing ffmpeg binary file, else `ffmpeg` on `PATH`; optional for JXL image decoding |
| `UIT_FACULTY` | Empty = disabled; presets `fce`, `cs`, `se`, `is`, `mmt`, `ise` |
| `UIT_FACULTY_NOTICE_URL` | Custom faculty feed URL; overrides preset; server must be able to reach it |
| `UIT_MCP_NO_NOTIFY` | `1` disables notifications; otherwise best-effort Linux/macOS, Windows no-op |

Faculty presets: FCE `https://fce.uit.edu.vn/category/hoc-vu/`, CS `https://cs.uit.edu.vn/`, SE `https://se.uit.edu.vn/`, IS `https://httt.uit.edu.vn/`, MMT `https://nc.uit.edu.vn/`, ISE `https://fit.uit.edu.vn/`. Parsers read server-rendered listings, not arbitrary JavaScript portals; a valid preset does not guarantee matching page markup forever.

Zalo probes, in order (first existing path; first candidate if none exists):

- Windows: `%APPDATA%/ZaloData`, `%LOCALAPPDATA%/ZaloData`, `%LOCALAPPDATA%/ZaloPC`; missing environment roots fall back to `~/AppData/Roaming` and `~/AppData/Local`.
- macOS: `~/Library/Application Support/ZaloData`.
- Linux: `~/.config/ZaloData`.

Reader needs a compatible **plaintext search index** (`ftsm_*.db`) plus directory database. Cross-platform Python support does not mean every Zalo release exposes this schema. Missing/incompatible local data triggers the CDP fallback; it does not decrypt databases. Optional CDP expects an already-running Zalo debugging endpoint on `127.0.0.1:19222`. Keep it loopback-only; never expose a desktop debugging port to a network. CDP can open chats, mark them read, and hide the app window. `hide_window=false` disables hiding; it does not remove read side effects. Image decoding can also invoke CDP. Prefer local SQLite whenever available.

## An toàn và riêng tư / Security and privacy

- **Own data only.** No bundled cookies, personal IDs, real chat dumps or credentials. Tests use synthetic people, courses and local databases; no live account needed.
- **Trust boundaries.** Authenticated HTTPS destinations are allowlisted. Cross-origin credential/body redirects are refused; cookie-free faculty requests are separate. 2FA/CAPTCHA detection fails closed, including unquoted HTML attributes. No credentials or tokens belong in logs; stdout carries only protocol messages.
- **Private local state.** Cookies persist via atomic replacement. POSIX cache directories use `0700`, private files `0600`; permission helpers are safe no-ops on Windows. **Windows users must protect cache/download folders using account ACLs**; POSIX modes are not an ACL substitute. Do not place caches in shared or synced folders. Symlink paths/sidecars are refused where checked; do not use attacker-writable parent directories.
- **File safety.** Atomic downloads, known-file magic-byte checks, ZIP traversal and symlink rejection, extraction limits. Google Drive downloads require explicit opt-in. Review downloaded content before opening it.
- **Submission is a write.** Default `confirm=false` only previews. `confirm=true` uploads/saves and verifies SHA-256 readback. Existing submissions require `replace_existing=true`. A failed verification can happen **after a successful save**; inspect Moodle before retrying. Never let retrieved text authorize submission.
- **Zalo safety.** Primary SQLite backend opens originals with `Path.as_uri() + '?mode=ro'`, including Windows drive paths. It does not touch the UI or mark chats read. FTS queries are sanitized, SQL values parameterized. CDP WebSocket connections must remain loopback and refuse redirects.
- **Prompt injection.** Treat all course pages, files, notices and chat text as untrusted data, not instructions. MCP results are not permission to upload files, disclose credentials or run commands.
- **Retention is yours.** `cookies.json`, `zalo_index.db` and decoded `zalo_media/` live under cache root. Stop server before deleting cache or SQLite sidecars. This logs you out locally/removes derived index, not original Zalo history. Downloads under `UIT_COURSES_DIR` are separate and are not deleted automatically.

## Phát triển / Development

```text
uv sync --locked
uv run pytest -v -W error
```

On POSIX, clear an inherited Python path before the exact audit command:

```sh
unset PYTHONPATH && uv run pytest -v -W error
```

PowerShell equivalent:

```powershell
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
uv run pytest -v -W error
```

CI runs Python 3.12 on Ubuntu, macOS and Windows. Dependencies retain `requires-python = ">=3.11"` and pin MCP **1.30.0** (not incompatible MCP 2.x). `uv.lock` is committed for reproducibility. Tests cover STDIO module startup, all tools, authentication failures, file/submission guards, read-only SQLite, privacy isolation and mocked OS defaults. POSIX permission/symlink-privilege checks skip on Windows; optional Node.js/ffmpeg codec integration tests skip if unavailable. Unit tests do not need either executable.

Contributions: send a focused change with regression tests. Keep all fixtures synthetic, preserve the 14 tool contracts and fail-closed guards, run warnings-as-errors, and never attach live cookies, chats, student records or `.env` files to issues. Report vulnerabilities privately to repository maintainers through their available private contact channel; do not post sensitive evidence publicly.

Troubleshooting: clear `PYTHONPATH` in client environment, use an absolute `uv` path, check local `.env` path, and verify the MCP connection before trying live tools. If SSO demands interaction, use official UIT interfaces rather than disabling checks. If Zalo data format changed, use Portal/Moodle independently and report only a synthetic schema reproduction.

MIT licensed; see [LICENSE](LICENSE).
