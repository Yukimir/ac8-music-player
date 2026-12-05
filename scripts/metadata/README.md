# 曲库维护

播放器首次遇到一个 Steam 构建会完整探查，并将构建号、资源包指纹、音源位置和曲目指纹写入程序旁的 `indexes/`。要验证直读和缓存，可用便携版的 `runtime/python.exe` 运行 `tests/check_game_sources.py --player 播放器目录 --game 游戏目录`。测试使用独立临时目录。

`library/legacy-song-ids.json` 保存 v1.2.1 曲库的固定指纹，用于兼容此前只记录曲目 ID 的播放列表和编排。维护新版本曲库时保留这份基准，新的录音和结构会自动得到各自的配置空间。

游戏更换录音或新增曲目时，可以从仓库根目录运行以下工具来维护曲库资料。

- `route_states.py` 使用本机 `work/registry.bin`、`work/music.xml` 和 `work/sfx-names.txt` 建立 Wwise 状态名称映射。
- `build_arrangements.py` 读取上述映射和音库，生成 `library/arrangements.json`。有本机收录版匹配结果时，也会读取 `work/arrangement-reference.json`。
- `build_import_manifest.py GAME BUILD --reference-library LIBRARY` 读取本机游戏资源、`work/types.json`、`work/meta/4727.bnk` 及已有的本机提取结果，生成 `library/import.json`。参考库需包含 `media-index.json` 和 `cockpit/`。
