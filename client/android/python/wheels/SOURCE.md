# Instaloader wheel 来源

- 包：`instaloader-4.16.1-py3-none-any.whl`（官方发布，无本地 wheel 补丁）
- 上游：`https://github.com/instaloader/instaloader`
- Release：`https://github.com/instaloader/instaloader/releases/tag/v4.16.1`
- Release commit：`1edcfb49130506d222d53ea283ae94334f99252c`
- PyPI 元数据：`https://pypi.org/pypi/instaloader/4.16.1/json`
- 下载：`https://files.pythonhosted.org/packages/08/f2/5ceb906ede1467d50c19f12170df106437f6ca83154b1cfa3897a993a06e/instaloader-4.16.1-py3-none-any.whl`
- 大小：75,823 字节
- SHA-256：`b32f1b0ace9fc0ac78a7e4b75f2f26f440daa89a129ba07e88817bdfb4b3e38e`
- 运行要求：Python >=3.10、requests >=2.25；本项目继续使用 Chaquopy Python 3.13 和下列精确依赖。

旧 fork `b1d233362e335cbbccba5c5e4b614a1032764118` 的核心修复（shortcode doc ID `27128499623469141`、web_info 归一化、CSRF bootstrap）已进入官方 4.16。对比基于旧 wheel（SHA-256 `fc3af6733a776d9bfcf20c24ef77aa3383d774e790ceb99080340d298199cd7c`）实物；旧 fork commit 当前无法从 GitHub 获取，不能声称重新验证其源码构建对应关系。4.16.1 通过公开帖子页替代失效的匿名 GraphQL 查询，不将其作为额外的 fallback 请求。维护时已验证 wheel 的 RECORD 哈希，且包内 9 个 Python 源文件与上述发布提交逐字节一致。

wheel 更新时必须固定新 commit、更新本文件校验值，并重新运行 Python fixture 和 Android APK 构建。

Chaquopy 构建同时精确锁定以下纯 Python 运行依赖，禁止只固定 `requests` 而让传递依赖随构建时间漂移：

- `requests==2.34.2`
- `charset-normalizer==3.4.9`
- `idna==3.18`
- `urllib3==2.7.0`
- `certifi==2026.7.22`
