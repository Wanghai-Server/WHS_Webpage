# GeoIP 数据来源与更新

本项目使用 **DB-IP Lite City** 离线数据库做登录风险判定，不把用户 IP 发送给第三方在线 API。

- 数据来源：<https://db-ip.com/>
- 许可：Creative Commons Attribution 4.0（CC BY 4.0），使用时需保留 DB-IP 署名。
- 默认路径：`data/geoip/dbip-city-lite.mmdb`
- 该文件较大且不进入版本库（`.gitignore` 已忽略 `data/geoip/`）。

## 更新

1. 从 DB-IP 下载当月 `dbip-city-lite-YYYY-MM.mmdb.gz`。
2. 解压为 `data/geoip/dbip-city-lite.mmdb`。
3. 重启后端（GeoIP 服务会在首次查询时懒加载）。
4. 建议每月更新并保留旧文件一份，出现异常时回滚。

```bash
cd /path/to/WHS_Webpage
curl -fL -o data/geoip/dbip-city-lite.mmdb.gz \
  "https://download.db-ip.com/free/dbip-city-lite-$(date +%Y-%m).mmdb.gz"
gzip -dc data/geoip/dbip-city-lite.mmdb.gz > data/geoip/dbip-city-lite.mmdb
```

若使用 GeoLite2 City，只需在 `data/config.json` 的
`security.geoip.database` 指向对应 mmdb 文件；解析字段兼容 `geoip2`。
数据库缺失或损坏时，登录风险降级为 `unknown`，不会阻塞登录。
