## 改了什么

<!-- 一句话说清这个 PR 解决什么问题。修 bug 就写现象，加功能就写使用场景。 -->

## 为什么这么做

<!-- 有没有考虑过别的做法？为什么没选？涉及取舍的地方最值得写。 -->

## 验证方式

<!-- 勾上实际跑过的。没跑的别勾——"应该没问题"不算验证。 -->

- [ ] `python -m ruff check .`
- [ ] `python app/tools/unit_test.py`
- [ ] `python app/tools/feature_test.py --no-net`（动了界面 / 下载 / 历史 / 偏好逻辑时）
- [ ] 手动跑过界面，走了一遍受影响的流程
- [ ] 改了壁纸相关逻辑：验证脚本自己写了还原逻辑，没把桌面留在测试图上

## 注意事项

- [ ] 没有新增运行时依赖（只允许 `requests` / `Pillow` / `certifi`）
- [ ] 新配置键已登记进 `DEFAULT_CONFIG`
- [ ] 提交里没有 `dist/`、`build/`、`docs/`、API Key 或本地路径
