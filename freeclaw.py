#!/usr/bin/env python3
"""
FreeClaw × OpenRouter — автоматический деплой OpenClaw через OpenRouter.

Использование:
  1. Заполни config.yaml (создаётся автоматически при первом запуске)
  2. python freeclaw.py
  3. Готово — бот работает, ротация ключей настроена.
"""

import json
import re
import secrets
import sys
import time
from pathlib import Path

import paramiko
import yaml
from rich.console import Console
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn
import os
from i18n import _t

console = Console()

CONFIG_PATH = Path(__file__).parent / "config.yaml"

BANNER = """
[bold cyan]╔═══════════════════════════════════════╗
║    ███████╗██████╗ ███████╗███████╗   ║
║    ██╔════╝██╔══██╗██╔════╝██╔════╝   ║
║    █████╗  ██████╔╝█████╗  █████╗     ║
║    ██╔══╝  ██╔══██╗██╔══╝  ██╔══╝     ║
║    ██║     ██║  ██║███████╗███████╗   ║
║    ╚═╝     ╚═╝  ╚═╝╚══════╝╚══════╝   ║
║               C L A W                 ║
║        OpenRouter × Qwen 3.6          ║
╚═══════════════════════════════════════╝[/bold cyan]
"""

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
PROXY_BASE_URL      = "http://localhost:20129/v1"

# The proxy handles automatic model fallback — openclaw is always configured
# to ask for Qwen 3.6, and the proxy transparently upgrades to the best
# available free model when Qwen is rate-limited.
PRIMARY_MODEL_ID = "qwen/qwen3.6-plus:free"


CONFIG_TEMPLATE = """\
# ╔════════════════════════════════════════════════════════════╗
# ║         FreeClaw × OpenRouter — конфигурация               ║
# ╚════════════════════════════════════════════════════════════╝
#
# 1. Заполни все поля ниже
# 2. Запусти:  python freeclaw.py
# 3. Готово — бот работает без ошибок рейт-лимитов
#
# Чтобы добавить ещё ключ/прокси — добавь строки в раздел keys
# и снова запусти скрипт. Всё обновится автоматически.

# ─── Telegram ────────────────────────────────────────────────────────────────

# Токен бота — получи у @BotFather в Telegram
bot_token: "1234567890:AABBCCddEEFFggHHiiJJkkLL..."

# Твой Telegram User ID — узнай у бота @userinfobot
telegram_user_id: 123456789

# Язык вывода / Output language: ru or en
lang: ru

# ─── Сервер ──────────────────────────────────────────────────────────────────

server:
  host: "195.209.218.236"       # IP или hostname сервера
  user: "ubuntu"                # пользователь SSH (обычно ubuntu или root)

  # Аутентификация: раскомментируй нужный вариант
  key_path: "my-server-key.pem"  # путь к .pem / .key файлу
  # password: "yourpassword"     # ИЛИ пароль


# ─── OpenRouter API ключи ────────────────────────────────────────────────────
#
# ВАЖНО: каждый ключ должен идти через свой прокси-сервер!
# Без разных прокси — все ключи с одного IP → общий IP-лимит OpenRouter.
# С прокси: каждый ключ = отдельный IP = независимый лимит (50 req/день каждый).
#
# Ключи:  https://openrouter.ai/settings/keys
# Прокси: https://proxys.io  /  https://proxy6.net

keys:
  - api_key: "sk-or-v1-ПЕРВЫЙ_КЛЮЧ_СЮДА"
    proxy: "http://user:pass@1.2.3.4:3128"

  - api_key: "sk-or-v1-ВТОРОЙ_КЛЮЧ_СЮДА"
    proxy: "http://user:pass@5.6.7.8:3128"

  # Добавляй сколько угодно:
  # - api_key: "sk-or-v1-ТРЕТИЙ_КЛЮЧ"
  #   proxy: "http://user:pass@9.10.11.12:3128"
"""


# ─── Config ───────────────────────────────────────────────────────────────────

def load_config() -> dict:
    """Load and validate config.yaml. Create template if missing."""
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(CONFIG_TEMPLATE, encoding="utf-8")
        console.print(Panel(
            _t(
                f"[bold yellow]config.yaml создан![/bold yellow]\n\nЗаполни файл [bold]{CONFIG_PATH}[/bold] и запусти скрипт снова.\n\nЧто нужно заполнить:\n  • [cyan]bot_token[/cyan]       — токен от @BotFather\n  • [cyan]telegram_user_id[/cyan] — твой ID (узнать у @userinfobot)\n  • [cyan]server.host[/cyan]      — IP сервера\n  • [cyan]server.key_path[/cyan]  — путь к .pem ключу (или password)\n  • [cyan]keys[/cyan]             — API ключи OpenRouter, каждый со своим прокси",
                f"[bold yellow]config.yaml created![/bold yellow]\n\nFill in [bold]{CONFIG_PATH}[/bold] and run the script again.\n\nWhat to fill in:\n  • [cyan]bot_token[/cyan]       — token from @BotFather\n  • [cyan]telegram_user_id[/cyan] — your ID (check with @userinfobot)\n  • [cyan]server.host[/cyan]      — server IP\n  • [cyan]server.key_path[/cyan]  — path to .pem key (or password)\n  • [cyan]keys[/cyan]             — OpenRouter API keys, each with its own proxy",
            ),
            title=_t("Первый запуск", "First run"), border_style="yellow",
        ))
        sys.exit(0)

    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    lang = cfg.get("lang", "ru")
    if lang not in ("ru", "en"):
        lang = "ru"
    os.environ["FREECLAW_LANG"] = lang
    import i18n as _i18n
    _i18n.LANG = lang

    errors = []

    bot_token = cfg.get("bot_token", "")
    if not re.match(r"^\d+:[A-Za-z0-9_-]{35,}$", str(bot_token)):
        errors.append(_t("bot_token — неверный формат (ожидается: 123456789:ABC...)", "bot_token — invalid format (expected: 123456789:ABC...)"))

    uid = cfg.get("telegram_user_id")
    if not uid or not str(uid).lstrip("-").isdigit():
        errors.append(_t("telegram_user_id — должно быть числом", "telegram_user_id — must be a number"))

    srv = cfg.get("server") or {}
    if not srv.get("host"):
        errors.append(_t("server.host — обязательное поле", "server.host — required field"))
    if not srv.get("key_path") and not srv.get("password"):
        errors.append(_t("server.key_path или server.password — нужен один из вариантов", "server.key_path or server.password — one is required"))

    keys_raw = cfg.get("keys") or []
    if not keys_raw:
        errors.append(_t("keys — нужен хотя бы один ключ", "keys — at least one key required"))
    validated_keys = []
    for i, entry in enumerate(keys_raw):
        if isinstance(entry, str):
            entry = {"api_key": entry, "proxy": None}
        key = entry.get("api_key", "")
        if not re.search(r"sk-or-[v0-9]+-[0-9a-f]{10,}", key):
            errors.append(_t(f"keys[{i}].api_key — неверный формат ключа OpenRouter", f"keys[{i}].api_key — invalid OpenRouter key format"))
            continue
        validated_keys.append({"key": key, "proxy": entry.get("proxy") or None})

    if errors:
        console.print(Panel(
            _t("[red bold]Ошибки в config.yaml:[/red bold]", "[red bold]Errors in config.yaml:[/red bold]") +
            "\n\n" +
            "\n".join(f"  [red]✗[/red] {e}" for e in errors) +
            _t(f"\n\nФайл: [bold]{CONFIG_PATH}[/bold]", f"\n\nFile: [bold]{CONFIG_PATH}[/bold]"),
            title=_t("Конфиг", "Config"), border_style="red",
        ))
        sys.exit(1)

    return {
        "bot_token": str(bot_token),
        "telegram_user_id": int(str(uid)),
        "server": srv,
        "keys": validated_keys,
    }


# ─── SSH ──────────────────────────────────────────────────────────────────────

def load_ssh_key(key_path: str):
    path = str(Path(key_path).expanduser())
    for key_cls in [paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey]:
        try:
            return key_cls.from_private_key_file(path)
        except Exception:
            continue
    raise ValueError(f"Не удалось загрузить ключ: {key_path}")


def make_ssh_client(server_cfg: dict) -> paramiko.SSHClient:
    host = server_cfg["host"]
    port = server_cfg.get("port", 22)
    user = server_cfg.get("user", "ubuntu")

    last_exc = None
    for attempt in range(1, 4):  # 3 attempts
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            if server_cfg.get("key_path"):
                pkey = load_ssh_key(server_cfg["key_path"])
                client.connect(host, port=port, username=user, pkey=pkey, timeout=15)
            elif server_cfg.get("password"):
                client.connect(host, port=port, username=user,
                               password=server_cfg["password"], timeout=15)
            else:
                ssh_config = paramiko.SSHConfig()
                config_file = Path.home() / ".ssh" / "config"
                if config_file.exists():
                    with open(config_file) as f:
                        ssh_config.parse(f)
                host_cfg = ssh_config.lookup(host)
                client.connect(
                    host_cfg.get("hostname", host),
                    port=int(host_cfg.get("port", port)),
                    username=host_cfg.get("user", user) or user,
                    look_for_keys=True,
                    allow_agent=True,
                    timeout=15,
                )
            return client
        except Exception as e:
            last_exc = e
            client.close()
            if attempt < 3:
                console.print(_t(
                    f"  [dim yellow]SSH попытка {attempt}/3 не удалась, повтор...[/dim yellow]",
                    f"  [dim yellow]SSH attempt {attempt}/3 failed, retrying...[/dim yellow]",
                ))
                time.sleep(3)

    console.print(Panel(
        _t(
            f"[red]Ошибка подключения к серверу:[/red] {last_exc}\n\nПроверь:\n• Правильный ли IP/hostname в config.yaml\n• Права на ключ: [bold]chmod 600 key.pem[/bold]\n• Открыт ли порт 22 в файерволе",
            f"[red]Server connection error:[/red] {last_exc}\n\nCheck:\n• Correct IP/hostname in config.yaml\n• Key permissions: [bold]chmod 600 key.pem[/bold]\n• Port 22 open in firewall",
        ),
        title="SSH Error", border_style="red"
    ))
    sys.exit(1)


def ssh_run(client: paramiko.SSHClient, cmd: str, check: bool = True,
            timeout: int = 600) -> tuple[str, str, int]:
    """Run command over SSH, return (stdout, stderr, exit_code)."""
    stdin, stdout, stderr = client.exec_command(cmd, get_pty=True, timeout=timeout)
    out_chunks = []
    while True:
        chunk = stdout.channel.recv(4096)
        if not chunk:
            break
        out_chunks.append(chunk.decode(errors="replace"))
    out = "".join(out_chunks)
    code = stdout.channel.recv_exit_status()
    if check and code != 0:
        raise RuntimeError(f"Command failed (exit {code}): {cmd}\n{out[-500:]}")
    return out, "", code


def ssh_write_file(client: paramiko.SSHClient, remote_path: str, content: str):
    """Write content to a remote file via SFTP."""
    sftp = client.open_sftp()
    with sftp.open(remote_path, "w") as f:
        f.write(content)
    sftp.close()



def _step(progress, task_id, msg: str):
    progress.update(task_id, description=msg)


# ─── Install steps ────────────────────────────────────────────────────────────

def _node_version(client: paramiko.SSHClient) -> str | None:
    out, _, code = ssh_run(client, "node --version 2>/dev/null", check=False)
    return out.strip() if code == 0 else None


def install_nodejs(client: paramiko.SSHClient, progress, task_id):
    ver = _node_version(client)
    if ver and ver.startswith("v22"):
        _step(progress, task_id, _t("  [green]✓[/green] Node.js v22 — уже установлен", "  [green]✓[/green] Node.js v22 — already installed"))
        return
    _step(progress, task_id, _t("  [yellow]⟳[/yellow] Устанавливаю Node.js v22...", "  [yellow]⟳[/yellow] Installing Node.js v22..."))
    ssh_run(client, "while fuser /var/lib/dpkg/lock-frontend >/dev/null 2>&1; do sleep 2; done")
    ssh_run(client, "curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -")
    ssh_run(client, "while fuser /var/lib/dpkg/lock-frontend >/dev/null 2>&1; do sleep 2; done && sudo apt-get install -y nodejs")
    ver = _node_version(client)
    if not (ver and ver.startswith("v22")):
        raise RuntimeError(f"Node.js v22 не установился (версия: {ver})")
    _step(progress, task_id, _t("  [green]✓[/green] Node.js v22 — установлен", "  [green]✓[/green] Node.js v22 — installed"))


def install_openclaw(client: paramiko.SSHClient, progress, task_id):
    _, _, code = ssh_run(client, "which openclaw", check=False)
    if code == 0:
        _step(progress, task_id, _t("  [green]✓[/green] OpenClaw — уже установлен", "  [green]✓[/green] OpenClaw — already installed"))
        return
    _step(progress, task_id, _t("  [yellow]⟳[/yellow] Устанавливаю OpenClaw...", "  [yellow]⟳[/yellow] Installing OpenClaw..."))
    ssh_run(client, "sudo npm install -g openclaw")
    _step(progress, task_id, _t("  [green]✓[/green] OpenClaw — установлен", "  [green]✓[/green] OpenClaw — installed"))


# Known Telegram API IPs across multiple datacenters
_TELEGRAM_IPS = [
    "149.154.167.220", "149.154.175.53", "149.154.175.55",
    "149.154.167.40",  "149.154.167.51", "149.154.175.100",
    "149.154.175.51",  "91.108.56.130",  "91.108.4.175",
]


def fix_telegram_hosts(client: paramiko.SSHClient, progress, task_id):
    """Pin an accessible Telegram API IP in /etc/hosts.

    Russian VPS providers often block the default api.telegram.org IP.
    This probes alternate datacenter IPs and rewrites /etc/hosts so that
    Node.js (and openclaw) always connect to a reachable IP — no proxy needed.
    """
    _step(progress, task_id, _t("  [yellow]⟳[/yellow] Проверяю доступность Telegram API...", "  [yellow]⟳[/yellow] Checking Telegram API availability..."))

    # Check if the current DNS target is already accessible
    check = (
        "curl -s -o /dev/null -w '%{http_code}' --max-time 4 "
        "https://api.telegram.org 2>/dev/null || echo 000"
    )
    out, _, _ = ssh_run(client, check, check=False)
    if out.strip() in ("200", "301", "302"):
        _step(progress, task_id, _t("  [green]✓[/green] Telegram API — доступен напрямую", "  [green]✓[/green] Telegram API — reachable directly"))
        return

    for ip in _TELEGRAM_IPS:
        out, _, _ = ssh_run(
            client,
            f"curl -s -o /dev/null -w '%{{http_code}}' --max-time 4 "
            f"https://{ip} -k -H 'Host: api.telegram.org' 2>/dev/null || echo 000",
            check=False,
        )
        if out.strip() in ("200", "301", "302"):
            ssh_run(client, "sudo sed -i '/api.telegram.org/d' /etc/hosts")
            ssh_run(client, f"echo '{ip} api.telegram.org' | sudo tee -a /etc/hosts")
            ssh_run(client, "sudo systemd-resolve --flush-caches 2>/dev/null || true")
            _step(progress, task_id, _t(
                f"  [green]✓[/green] Telegram API → [dim]{ip}[/dim] (hosts фикс)",
                f"  [green]✓[/green] Telegram API → [dim]{ip}[/dim] (hosts fix)",
            ))
            return

    _step(progress, task_id, _t(
        "  [yellow]⚠[/yellow] Доступный IP Telegram не найден — бот может не работать",
        "  [yellow]⚠[/yellow] No reachable Telegram IP found — bot may not work",
    ))


def configure_openclaw_openrouter(client: paramiko.SSHClient, bot_token: str,
                                   keys: list[dict], telegram_user_id: int,
                                   progress, task_id) -> str:
    """Write ~/.openclaw/openclaw.json. Always uses local proxy for key rotation.

    The proxy handles automatic model fallback — openclaw always asks for
    Qwen 3.6, and the proxy silently switches to the best available free model.
    """
    _step(progress, task_id, _t("  [yellow]⟳[/yellow] Настраиваю OpenClaw...", "  [yellow]⟳[/yellow] Configuring OpenClaw..."))
    gateway_token = secrets.token_hex(24)
    config = {
        "models": {
            "mode": "merge",
            "providers": {
                "openrouter": {
                    "baseUrl": PROXY_BASE_URL,
                    "api": "openai-completions",
                    "apiKey": keys[0]["key"],
                    "models": [{
                        "id": PRIMARY_MODEL_ID,
                        "name": "Qwen 3.6 (auto-fallback via OpenRouter)",
                        "contextWindow": 1_000_000,
                        "maxTokens": 8192
                    }]
                }
            }
        },
        "channels": {
            "telegram": {
                "enabled": True,
                "botToken": bot_token,
                "dmPolicy": "allowlist",
                "allowFrom": [str(telegram_user_id)]
            }
        },
        "gateway": {
            "mode": "local",
            "bind": "lan",
            "auth": {"mode": "token", "token": gateway_token}
        }
    }
    config_str = json.dumps(config, indent=2, ensure_ascii=False)
    ssh_run(client, "mkdir -p ~/.openclaw")
    ssh_write_file(client, "/tmp/openclaw.json", config_str)
    ssh_run(client, "mv /tmp/openclaw.json ~/.openclaw/openclaw.json")
    _step(progress, task_id, _t("  [green]✓[/green] Конфиг OpenClaw записан", "  [green]✓[/green] OpenClaw config written"))
    return gateway_token


def deploy_proxy(client: paramiko.SSHClient, keys: list[dict],
                 server_user: str, server_home: str, progress, task_id):
    """Upload openrouter_proxy.py, write keys+proxies file, create systemd service."""
    _step(progress, task_id, _t("  [yellow]⟳[/yellow] Деплою прокси ротации ключей...", "  [yellow]⟳[/yellow] Deploying key rotation proxy..."))

    proxy_script = Path(__file__).parent / "openrouter_proxy.py"
    if not proxy_script.exists():
        raise RuntimeError(f"openrouter_proxy.py не найден рядом с freeclaw.py")

    freeclaw_dir = f"{server_home}/.freeclaw"
    ssh_run(client, f"mkdir -p {freeclaw_dir}")

    sftp = client.open_sftp()
    sftp.put(str(proxy_script), f"{freeclaw_dir}/openrouter_proxy.py")
    i18n_script = Path(__file__).parent / "i18n.py"
    if i18n_script.exists():
        sftp.put(str(i18n_script), f"{freeclaw_dir}/i18n.py")
    sftp.close()

    # Write keys file — list of {key, proxy} objects
    keys_json = json.dumps(keys, indent=2)
    ssh_write_file(client, f"{freeclaw_dir}/proxy_keys.json", keys_json)

    lang_env = os.environ.get("FREECLAW_LANG", "ru")

    unit = f"""[Unit]
Description=OpenRouter Key Rotation Proxy
After=network.target

[Service]
Type=simple
User={server_user}
ExecStart=/usr/bin/python3 {freeclaw_dir}/openrouter_proxy.py
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal
Environment=FREECLAW_LANG={lang_env}

[Install]
WantedBy=multi-user.target
"""
    ssh_write_file(client, "/tmp/openrouter-proxy.service", unit)
    ssh_run(client, "sudo mv /tmp/openrouter-proxy.service /etc/systemd/system/openrouter-proxy.service")
    ssh_run(client, "sudo systemctl daemon-reload")
    ssh_run(client, "sudo systemctl enable --now openrouter-proxy")
    proxied = sum(1 for k in keys if k.get("proxy"))
    _step(progress, task_id, _t(
        f"  [green]✓[/green] Прокси запущен ({len(keys)} ключ(а), {proxied} с персональным прокси)",
        f"  [green]✓[/green] Proxy started ({len(keys)} key(s), {proxied} with personal proxy)",
    ))


def ensure_openclaw_service(client: paramiko.SSHClient, server_user: str,
                             server_home: str, progress, task_id):
    """Create and start openclaw systemd service."""
    _step(progress, task_id, _t("  [yellow]⟳[/yellow] Настраиваю systemd сервис openclaw...", "  [yellow]⟳[/yellow] Setting up openclaw systemd service..."))

    claw_bin, _, _ = ssh_run(client, "which openclaw", check=False)
    claw_bin = claw_bin.strip() or "/usr/bin/openclaw"

    unit = f"""[Unit]
Description=OpenClaw AI Agent (OpenRouter)
After=network.target

[Service]
Type=simple
User={server_user}
Environment=HOME={server_home}
ExecStart={claw_bin} gateway
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
"""
    ssh_write_file(client, "/tmp/openclaw.service", unit)
    ssh_run(client, "sudo mv /tmp/openclaw.service /etc/systemd/system/openclaw.service")
    ssh_run(client, "sudo systemctl daemon-reload")
    ssh_run(client, "sudo systemctl enable openclaw")
    ssh_run(client, "sudo systemctl restart openclaw")
    _step(progress, task_id, _t("  [green]✓[/green] openclaw — запущен", "  [green]✓[/green] openclaw — started"))


def show_proxy_status(client: paramiko.SSHClient):
    """Query proxy /proxy/status via SSH curl and print per-key remaining limits."""
    out, _, code = ssh_run(
        client,
        "curl -s --max-time 5 http://127.0.0.1:20129/proxy/status 2>/dev/null",
        check=False,
    )
    if code != 0 or not out.strip():
        return
    try:
        data = json.loads(out.strip())
    except Exception:
        return

    key_statuses = data.get("keys", [])
    if not key_statuses:
        return

    LIMIT = 50  # LIMIT_PER_DAY, see openrouter_proxy.py
    total_rem = 0

    rows = []
    for ks in key_statuses:
        suffix = ks.get("key_suffix", "?")
        day_count = ks.get("day_count", 0)
        remaining = max(0, LIMIT - day_count)
        total_rem += remaining
        cooling = ks.get("cooling", False)
        cooldown_secs = ks.get("cooldown_secs", 0)
        daily_exhausted = ks.get("daily_exhausted", False)

        if daily_exhausted:
            status_str = "[red]✗ дневной лимит[/red]"
        elif cooling:
            status_str = f"[yellow]⏸ охл. {cooldown_secs}с[/yellow]"
        elif remaining == 0:
            status_str = "[red]✗ исчерпан[/red]"
        else:
            status_str = "[green]✓ активен[/green]"

        filled = round(remaining / LIMIT * 10)
        bar = "[cyan]" + "█" * filled + "[/cyan][dim]" + "░" * (10 - filled) + "[/dim]"
        rows.append(
            f"    [dim]...{suffix}[/dim]  {bar}  "
            f"[bold]{remaining:2d}[/bold]/{LIMIT} req/day  {status_str}"
        )

    total_max = len(key_statuses) * LIMIT
    pct = round(total_rem / total_max * 100) if total_max else 0

    console.print()
    console.print(_t("  [bold]Остаток лимитов по ключам:[/bold]", "  [bold]Key limits remaining:[/bold]"))
    for row in rows:
        console.print(row)

    note = ""
    if any(ks.get("daily_exhausted") for ks in key_statuses):
        note = _t(
            "  [dim yellow]⚠ Ключи с дневным лимитом обновятся в 00:00 UTC[/dim yellow]\n",
            "  [dim yellow]⚠ Keys at daily limit will reset at 00:00 UTC[/dim yellow]\n",
        )
    console.print(_t(
        f"\n  [dim]Итого:[/dim]  [bold cyan]{total_rem}/{total_max}[/bold cyan] req/day доступно  [dim]({pct}%)[/dim]",
        f"\n  [dim]Total:[/dim]  [bold cyan]{total_rem}/{total_max}[/bold cyan] req/day available  [dim]({pct}%)[/dim]",
    ))
    if note:
        console.print(note)


def verify_openclaw(client: paramiko.SSHClient, progress, task_id) -> bool:
    """Wait up to 15 s for openclaw service to become active."""
    _step(progress, task_id, _t("  [yellow]⟳[/yellow] Проверяю статус openclaw...", "  [yellow]⟳[/yellow] Checking openclaw status..."))
    deadline = time.time() + 15
    while time.time() < deadline:
        _, _, code = ssh_run(client, "systemctl is-active openclaw", check=False)
        if code == 0:
            _step(progress, task_id, _t("  [green]✓[/green] openclaw активен", "  [green]✓[/green] openclaw is active"))
            return True
        time.sleep(2)
    _step(progress, task_id, _t("  [yellow]⚠[/yellow] openclaw не ответил за 15 сек", "  [yellow]⚠[/yellow] openclaw did not respond in 15s"))
    return False


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    console.print(BANNER)

    cfg = load_config()
    keys = cfg["keys"]
    server_cfg = cfg["server"]
    server_user = server_cfg.get("user") or "ubuntu"
    server_home = f"/home/{server_user}"

    console.print(f"  Конфиг: [dim]{CONFIG_PATH}[/dim]")
    console.print(_t(
        f"  Ключей: [cyan]{len(keys)}[/cyan]  (лимит ~[cyan]{len(keys) * 50}[/cyan] req/day)\n  Модель: [cyan]Qwen 3.6[/cyan] + авто-фоллбэк на 9 резервных\n",
        f"  Keys: [cyan]{len(keys)}[/cyan]  (limit ~[cyan]{len(keys) * 50}[/cyan] req/day)\n  Model: [cyan]Qwen 3.6[/cyan] + auto-fallback to 9 backups\n",
    ))

    console.print(_t("[bold]Разворачиваю агента...[/bold]\n", "[bold]Deploying agent...[/bold]\n"))

    with Progress(SpinnerColumn(), TextColumn("{task.description}"), console=console) as progress:
        task = progress.add_task(_t("  Подключение к серверу...", "  Connecting to server..."), total=None)

        client = make_ssh_client(server_cfg)
        _step(progress, task, _t("  [green]✓[/green] Подключён к серверу", "  [green]✓[/green] Connected to server"))

        install_nodejs(client, progress, task)
        install_openclaw(client, progress, task)
        fix_telegram_hosts(client, progress, task)
        deploy_proxy(client, keys, server_user, server_home, progress, task)
        configure_openclaw_openrouter(
            client, cfg["bot_token"], keys,
            cfg["telegram_user_id"], progress, task,
        )
        ensure_openclaw_service(
            client, server_user, server_home, progress, task,
        )
        ok = verify_openclaw(client, progress, task)

    show_proxy_status(client)
    client.close()

    console.print("\n" + "═" * 44)
    if ok:
        console.print(_t("[bold green]🎉 OpenClaw запущен![/bold green]", "[bold green]🎉 OpenClaw is running![/bold green]"))
        console.print(_t("  Модель:  [cyan]Qwen 3.6[/cyan] (авто-фоллбэк на 9 резервных)", "  Model:  [cyan]Qwen 3.6[/cyan] (auto-fallback to 9 backups)"))
        console.print(_t(
            f"  Ключей:  [cyan]{len(keys)}[/cyan]  (~{len(keys) * 50} req/day)",
            f"  Keys:  [cyan]{len(keys)}[/cyan]  (~{len(keys) * 50} req/day)",
        ))
        console.print(_t("\nОткрой Telegram и напиши своему боту.", "\nOpen Telegram and message your bot."))
        console.print(_t(
            "\n[dim]Чтобы добавить ключ — добавь запись в config.yaml → keys[/dim]\n[dim]и запусти скрипт снова. Всё обновится автоматически.[/dim]",
            "\n[dim]To add a key — add an entry to config.yaml → keys[/dim]\n[dim]and run the script again. Everything updates automatically.[/dim]",
        ))
    else:
        console.print(_t("[bold yellow]⚠ Сервис запускается, подожди минуту и напиши боту.[/bold yellow]", "[bold yellow]⚠ Service is starting, wait a moment and message your bot.[/bold yellow]"))
    console.print("═" * 44 + "\n")


if __name__ == "__main__":
    main()

