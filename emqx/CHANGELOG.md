# Changelog

## v5.9.3

Add-on 5.9.3；EMQX broker 5.8.9（不變）。

- 設定頁的翻譯修正：拿掉 1883／8083／8084／8883／18083 五個連接埠的說明。
  本 Add-on 使用主機網路、沒有宣告連接埠，Home Assistant 不會顯示「網路」區塊，
  這五條說明沒有地方出現；連接埠改列在說明文件的「連線設定 → 連接埠」。
- ngrok 三個選項的名稱與說明改成和 PaaS 服務頁同一套用語（「對外開放 MQTT（ngrok）」、
  「ngrok Authtoken」、「ngrok 保留位址（選填）」），並寫明明文 TCP 的風險與何時生效。
  選項的鍵名、型別與預設值都沒變，既有設定照用。
- 開啟 ngrok 的風險寫清楚（設定頁「對外開放 MQTT（ngrok）」的說明與說明文件「安全性提醒」）：
  經 ngrok 連入的用戶端在 EMQX 看來都是本機 127.0.0.1，EMQX 內建的授權規則讓本機能讀寫
  所有主題（含 `#` 與 `$SYS/#`），所以任何連得進來的帳號都讀得到所有裝置的訊息、帳號之間的
  權限隔離失效。建議只在需要時開啟、先關閉匿名連線（本 Add-on 預設允許匿名）、使用強密碼。
  只改說明，Add-on 不改動 EMQX 的授權規則。
- 說明文件也寫明本 Add-on 為什麼沒有 PaaS 的 PROXY protocol 選項（會讓區網 1883 用戶端連不上）。
- 沒有程式、映像、資料或連接埠的變更；升級不需要任何動作。

## v5.9.2

Add-on 5.9.2; EMQX broker 5.8.9 (unchanged).

- ngrok forwards the port EMQX's MQTT TCP listener actually binds. It used to
  forward 1883 always; with the listener moved through
  `EMQX_LISTENERS__TCP__DEFAULT__BIND` (for example to run next to the
  Mosquitto add-on, which keeps 1883) the tunnel would have published
  whatever else listens on 1883. Both `1885` and `ip:1885` forms are read;
  a value without a valid port leaves ngrok idle instead of falling back
  to 1883
- Docs: how to run EMQX next to the Mosquitto add-on (move the TCP listener
  to 1885 and turn off the SSL listener with two `env_vars`)

## v5.9.1

Add-on 5.9.1; EMQX broker 5.8.9 (the last Apache-2.0 open-source release;
5.9+ is the Business Source License enterprise edition and is not used).

- Add-on and broker versions are now stated separately everywhere
  (add-on 5.9.x ships EMQX 5.8.9)
- Erlang cookie: each installation now generates its own random cookie on
  first start and keeps it in `/data/emqx/node.cookie` (mode 600). It used to
  be the Home Assistant hostname, which anyone on the LAN could guess
- Node name is pinned in `/data/emqx/node.name`. Existing installations keep
  the node name their database already uses, so all data (users,
  authentication, ACL, rules) is kept; renaming the Home Assistant host no
  longer switches EMQX to an empty database. New installations use
  `emqx@127.0.0.1`
- The node name's host is mapped to 127.0.0.1 so `emqx ctl` keeps working
- The add-on log no longer prints `env_vars` values, only their names
- Add a Supervisor watchdog on `/api/v5/status`
- Build: EMQX and ngrok downloads retry on flaky networks, and are verified
  against pinned SHA-256 checksums before they are unpacked; a mismatch fails
  the build
- Build: ngrok is pinned to 3.39.11 (it used to follow the floating "stable"
  build)
- Build: `procps` is no longer pinned to a Debian point release, which broke
  local builds after a Debian 13 update
- Base image `ghcr.io/hassio-addons/debian-base` 9.2.0 → 9.5.0 (still Debian 13)
- CI: reject any EMQX other than 5.8.x and check that versions agree
- Docs: correct MQTT broker host names (`a0d7b954-emqx` is the community
  add-on's name and does not apply here), and warn about anonymous MQTT, the
  default Dashboard login and ngrok exposure
- Unchanged on purpose: anonymous MQTT access and the default Dashboard
  login `admin` / `public` behave as before

## v5.9.0

Add-on 5.9.0; EMQX broker **5.8.9** (unchanged). The "5.9.0" is the add-on
version only. It is not EMQX 5.9.0, which was never released as open source.

- Add built-in ngrok TCP tunnel for raw MQTT on port 1883
- Log the resolved public ngrok URL to the add-on log
- New options: `ngrok_enabled`, `ngrok_authtoken`, `ngrok_tcp_addr`
- MQTT-over-WebSocket (8083) remains out of scope (use Cloudflare Tunnel)

## v5.8.9

- Initial WOOWTECH fork of hassio-addons/addon-emqx
- EMQX v5.8.9
- Traditional Chinese translations and documentation
- WOOWTECH branding
