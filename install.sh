#!/usr/bin/env bash
# Resale-Watcher 一键部署到 NAS / Linux（Debian/Ubuntu LXC 或裸机，root 运行）。
#
#   bash install.sh                        安装 / 升级（先自动 git pull）
#   bash install.sh --no-pull              不拉代码，用目录里现有的代码装
#   bash install.sh --uninstall [--purge]  卸载服务；加 --purge 连 .venv、.env、logs/ 一起删
#
# 先 git pull 拉最新代码，再做四件事：装 uv（自带独立 Python，不依赖系统 python）→ 建 .venv 装依赖 →
# 备好 .env 并验证能连上 MySQL → 生成 systemd 服务并启动。
#
# 幂等：任何一步失败会立刻停下并报错，修完重跑即可；
#      升级路径 `bash install.sh` 也能反复跑。
# 路径全部由脚本自身位置推导，仓库克隆到哪都行。
set -euo pipefail

SVC=resale-watcher
PYVER=3.12

# ---- 1. 定位项目 ----
APP="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -f "$APP/main.py" ]          || { echo "❌ $APP 下没有 main.py —— install.sh 必须放在项目根目录"; exit 1; }
[ -f "$APP/requirements.txt" ] || { echo "❌ $APP 下没有 requirements.txt"; exit 1; }
[ "$(id -u)" -eq 0 ]           || { echo "❌ 需要 root（要写 /etc/systemd/system）"; exit 1; }
echo "✔ 项目目录: $APP"

# ---- 1.2 参数 ----
NO_PULL=0; UNINSTALL=0; PURGE=0
for a in "$@"; do
  case "$a" in
    --no-pull)   NO_PULL=1 ;;
    --uninstall) UNINSTALL=1 ;;
    --purge)     PURGE=1 ;;
    *) echo "用法：bash install.sh [--no-pull]  |  bash install.sh --uninstall [--purge]"; exit 1 ;;
  esac
done
[ "$PURGE" = 0 ] || [ "$UNINSTALL" = 1 ] || { echo "❌ --purge 要和 --uninstall 一起用"; exit 1; }

# ---- 1.3 卸载：停掉并删除 systemd 服务；--purge 再删 .venv、.env、logs/（代码不删，MySQL 里的库不碰）----
if [ "$UNINSTALL" = 1 ]; then
  UNIT="/etc/systemd/system/${SVC}.service"
  if [ -f "$UNIT" ]; then
    # 指着别的目录的服务（另一份克隆装的）不归这一份管
    WD="$(sed -n 's/^WorkingDirectory=//p' "$UNIT" | head -1)"
    [ -z "$WD" ] || [ "$WD" = "$APP" ] || { echo "❌ $UNIT 指着 $WD，不是这一份装的，没动"; exit 1; }
    systemctl disable --now "$SVC" >/dev/null 2>&1 || true
    rm -f "$UNIT"
    systemctl daemon-reload
    systemctl reset-failed "$SVC" >/dev/null 2>&1 || true
    echo "✔ 已停止并删除服务 $SVC"
  else
    echo "✔ 没有 $UNIT，服务没装过（或已经卸载）"
  fi
  if [ "$PURGE" = 1 ]; then
    rm -rf "$APP/.venv" "$APP/.env" "$APP/logs"
    echo "✔ 已删除 .venv、.env（含数据库密码）和 logs/"
  else
    echo "   保留了 .venv、.env 和 logs/；连它们一起删：bash install.sh --uninstall --purge"
  fi
  echo "   MySQL 里的库（规则、商品、设置）没碰；不要了去数据库里自己删"
  echo "   uv 和它下载的 Python 是整台机器共用的，没动（确定不要了：rm -rf ~/.local/bin/uv* ~/.local/share/uv）"
  echo "   项目代码还在 $APP，不需要了直接删掉这个目录"
  exit 0
fi

# ---- 1.4 拉最新代码（--no-pull 跳过；不是 git 仓库或没装 git 也跳过）----
# 用仓库主人的身份跑 git：root 直接操作别人的仓库会被 git 拒绝（dubious ownership），
# 硬绕过去又会在 .git 里留下 root 的文件，主人之后自己 git pull 就没权限了。
# 拉到新提交就换新版 install.sh 从头跑，免得旧脚本装新代码。
if [ "$NO_PULL" = 0 ] && [ -d "$APP/.git" ] && command -v git >/dev/null 2>&1; then
  OWNER="$(stat -c %U "$APP")"
  if [ "$OWNER" = root ]; then
    g() { git -C "$APP" "$@"; }
  else
    # 属主的 UID 在这台机器上没有账户（目录是从别处拷进容器的）时 stat 给 UNKNOWN、getent 失败，
    # 原先 set -e 让脚本在这里一声不吭地退出
    OWNER_HOME="$(getent passwd "$OWNER" | cut -d: -f6)" || {
      echo "❌ 项目目录的属主「$OWNER」在这台机器上没有账户，没法用它的身份拉代码。"
      echo "   要么 chown -R root:root \"$APP\"，要么先跳过拉取：bash install.sh --no-pull"; exit 1; }
    g() { runuser -u "$OWNER" -- env HOME="$OWNER_HOME" git -C "$APP" "$@"; }
  fi
  OLD="$(g rev-parse HEAD)"
  g pull --ff-only -q || { echo "❌ git pull 失败（没联网、本地改过代码或和远端分叉了）。处理好再重跑；只想用现在的代码装：bash install.sh --no-pull"; exit 1; }
  NEW="$(g rev-parse HEAD)"
  if [ "$OLD" != "$NEW" ]; then
    echo "✔ 代码已更新 ${OLD:0:7} → ${NEW:0:7}，用新版 install.sh 重新开始"
    exec bash "$APP/install.sh" --no-pull
  fi
  echo "✔ 代码已是最新（${NEW:0:7}）"
fi

# ---- 2. uv ----
export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  echo "→ 安装 uv …"
  apt-get update -qq
  apt-get install -y -qq curl ca-certificates
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi
command -v uv >/dev/null 2>&1 || { echo "❌ uv 安装失败，检查能否联网"; exit 1; }
echo "✔ uv $(uv --version)"

# ---- 3. 虚拟环境 ----
cd "$APP"
uv python install "$PYVER"
# 【必须先判存在再建】`uv venv` 撞上已有目录会直接报错退出，set -e 会让整个脚本中止 ——
# 升级路径 `bash install.sh` 会 100% 停在这里，旧代码继续跑而你以为已经升级了。
if [ ! -x "$APP/.venv/bin/python" ] || ! "$APP/.venv/bin/python" -V 2>/dev/null | grep -q "$PYVER"; then
  systemctl stop "$SVC" 2>/dev/null || true      # 别在运行中的解释器脚下换掉 site-packages
  uv venv --clear --python "$PYVER"
fi
uv pip install -r requirements.txt

PY="$APP/.venv/bin/python"
[ -x "$PY" ] || { echo "❌ 虚拟环境没建出来：$PY"; exit 1; }
"$PY" -c "import httpx, nicegui, pymysql, cryptography" || { echo "❌ 依赖没装全"; exit 1; }
echo "✔ 依赖 OK（$("$PY" -V)）"

# ---- 4. 配置 ----
if [ ! -f .env ]; then
  cp .env.example .env
  echo "⚠ 已从 .env.example 生成 .env —— 里面的数据库密码是示例值，改完再往下跑"
fi
# .env 里存着数据库密码，别让同机其它账号读到
chmod 600 .env

# 数据库连不上的话，服务起来也只会在日志里刷错误 —— 不如在这里就说清楚
echo "→ 验证数据库连接 …"
"$PY" - <<'PYEOF' || { echo "❌ 连不上数据库，检查 .env 里的 DB_HOST/DB_USER/DB_PASSWORD 和网络"; exit 1; }
import sys
sys.path.insert(0, ".")
from db import store
store.init_schema()
n = len(store.get_rules())
print(f"✔ 数据库 OK，建表完成，现有 {n} 条规则" + ("（跑 ./run.sh seed 写入起步规则）" if n == 0 else ""))
PYEOF

# WEB_HOST 默认 127.0.0.1（见 config.py），NAS 上不改成 0.0.0.0 就只有本机能访问。
# 【只在首次部署时改】原先这里无条件 sed 成 0.0.0.0，于是每次 bash install.sh
# 都会把用户自己改回 127.0.0.1 的设置再撤掉一次 —— 把本脚本结尾推荐的缓解措施
# （"真要暴露到不可信网络，请加一层 Basic Auth"）连同用户的决定一起抹掉。
if ! grep -q '^WEB_HOST=' .env; then
  echo "WEB_HOST=0.0.0.0" >> .env
  echo "✔ 首次部署，已设 WEB_HOST=0.0.0.0（局域网可访问）"
else
  echo "✔ 保留你现有的 $(grep '^WEB_HOST=' .env)（升级不覆盖这一项）"
fi

# ---- 5. systemd ----
cat > "/etc/systemd/system/${SVC}.service" <<EOF
[Unit]
Description=Resale-Watcher
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$APP
ExecStart=$PY main.py
Restart=always
RestartSec=10
NoNewPrivileges=yes
# 本服务不需要写 $APP 以外的任何地方，也不需要提权
PrivateTmp=yes
# 日志：应用自己写 logs/watch.log（带轮转），systemd 这边只会收到启动期的输出
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "$SVC" >/dev/null 2>&1 || true
systemctl restart "$SVC"
# 起得慢一点也正常：要建表、建 Mercari 客户端
for _ in $(seq 10); do systemctl is-active --quiet "$SVC" && break; sleep 1; done

if systemctl is-active --quiet "$SVC"; then
  PORT="$(sed -n 's/^WEB_PORT=\([0-9]*\).*/\1/p' .env | head -1)"; PORT="${PORT:-2334}"
  IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
  echo
  echo "✅ 部署完成 → http://${IP:-<NAS_IP>}:${PORT}"
  # 【按 .env 实际写的说】原先这里不管绑的是什么都打印「已绑 0.0.0.0」
  BIND="$(sed -n 's/^WEB_HOST=\(.*\)$/\1/p' .env | head -1)"
  if [ "${BIND:-127.0.0.1}" != "127.0.0.1" ]; then
    echo "   面板绑在 ${BIND}，默认不用登录；要设密码到面板「设置」页填 panel_password（10 秒生效）"
  fi
  echo
  echo "   日志: journalctl -u ${SVC} -f   或   tail -f ${APP}/logs/watch.log"
  echo "   状态: ${APP}/run.sh status"
  echo "   升级: bash install.sh（会自动 git pull）     卸载: bash install.sh --uninstall"
else
  echo "❌ 启动失败，最近日志："
  journalctl -u "$SVC" -n 30 --no-pager
  exit 1
fi
