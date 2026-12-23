# 讓不同地點的朋友連線（部署指南）

房間資料存在伺服器記憶體中，所以**只能跑單一程序**（不要開多個 worker 或多個實例）。

## 方法 A：臨時分享（最快，免部署）
1. 雙擊 `start.bat` 開啟「伺服器控制台」。
2. 按「建立公開網址」。第一次會自動下載 cloudflared（約 30 MB）。
3. 控制台會顯示 `https://xxxx.trycloudflare.com`（並嘗試縮短），複製給朋友即可。
4. 關掉控制台，網址就失效。每次網址都不一樣，適合臨時玩一晚。

## 方法 B：Render（免費方案，永久網址）
1. 把整個遊戲資料夾推到一個 GitHub 儲存庫。
2. Render Dashboard → New → Blueprint（或 Web Service，Runtime 選 Docker）→ 選該儲存庫。
   本專案已附 `render.yaml` 與 `Dockerfile`，直接部署即可。
3. 部署完成會得到 `https://sheji-youxi-xxxx.onrender.com`。
4. 注意：Render 免費方案閒置約 15 分鐘會休眠，之後第一次連線要等約 30 秒喚醒；
   休眠或重新部署時所有房間都會消失。要常駐需升級付費方案。

## 方法 C：自己的 VPS／Docker 主機
    docker build -t sheji-youxi .
    docker run -d -p 8000:8000 --restart unless-stopped sheji-youxi
前面放 Caddy 或 Nginx 做 HTTPS，並確認有轉發 WebSocket（Upgrade 標頭）。
Caddy 範例（自動 HTTPS）：
    你的網域.com {
        reverse_proxy localhost:8000
    }

## 環境變數（可選）
| 變數 | 預設 | 說明 |
|---|---|---|
| PORT | 8000 | 監聽埠（平台通常會自動設定） |
| ALLOWED_ORIGINS | 空 | 逗號分隔的允許來源，例如 `https://game.example.com`。空白＝只允許與網站同網域 |
| MAX_ROOMS | 50 | 伺服器房間總數上限 |
| MAX_ROOMS_PER_IP | 5 | 每個 IP 可建立的房間數 |
| MAX_CONN_PER_IP | 12 | 每個 IP 同時連線數 |
| TICK_RATE | 30 | 伺服器每秒更新次數（10～60）；伺服器效能不足時可調低 |
| ADMIN_NAME | 郭子豪 | 名字等於這個值的玩家可調整房間的血量／傷害／射速 |

## 安全說明
- 伺服器已加入：輸入驗證（拒絕 NaN／Infinity／超大數字）、訊息大小與頻率限制、
  閒置 30 秒踢除、每 IP 建房／連線／API 次數限制、來源檢查、基本安全標頭、遊戲迴圈例外保護。
- 部署在代理後方時，`--proxy-headers --forwarded-allow-ips='*'` 讓伺服器讀取真實用戶 IP。
  這只適合「外界無法直接連到應用程式、只能經過平台代理」的環境（Render、Docker 後面有 Caddy 等）。
  若你的程式直接暴露在公網，請把 `*` 改成代理的 IP。
- 這仍是娛樂用途的遊戲：沒有帳號系統，也不防外掛（例如玩家自己改前端）。
