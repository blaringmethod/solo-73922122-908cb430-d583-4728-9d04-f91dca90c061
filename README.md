# 合唱分声部伴奏服务 (Choir Practice Accompaniment)

团员独自练唱时，下载"只含其他声部"的伴奏选段：把自己声部静音，其余声部
逐采样相加、求和后才限幅，输出可单独播放的 WAV。

## 功能

- `POST /tracks` — 录音师上传整首歌：**至多 8 条**同一采样率的**单声道 16 位
  PCM WAV**。文件名去扩展名即为声部名（如 `soprano.wav` → `soprano`）。
  每条录音都从曲首算起；短轨尾部自动按静音处理，伴奏长度取最长一轨。
- `POST /mixes` — 团员**领伴奏编号**。编号定格领号那一刻的各声部录音版本。
- `GET /mixes/{id}/segment?mute=<声部>&start=<起始采样号>&count=<采样数>` —
  下载选段 WAV（`audio/wav`，带附件文件名）。其余声部 int32 累加后限幅到
  int16；`count` 超出伴奏长度时自动截断。
- `PUT /tracks/{part}` — 录音师**换轨**。文件先落暂存、校验通过才切换；
  换轨失败（非 WAV/立体声/非 16 位/采样率不符）时**继续用原轨**。
  之后发出的编号包含新录音；已发编号永远沿用领号时的录音，**重启后不变**。
- `GET /tracks`、`GET /mixes/{id}` — 查看当前曲目与编号信息。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

数据持久化在命名卷 `choir-data`（容器内 `/app/data`）：版本化音轨文件 +
`state.json`，容器重启后已发编号照常取段。

本地开发（无 Docker）：

```bash
pip install -r requirements.txt
DATA_DIR=./data uvicorn app.asgi:app --reload
pytest tests/ -q
```

## 在 /docs 演示选段下载

1. 生成演示音频：`python scripts/make_demo_wavs.py /tmp/demo`（4 条 44.1 kHz
   正弦声部，alto 较短用于演示尾部补静音）。
2. 打开 `http://localhost:8000/docs`：
   - `POST /tracks` → 添加 4 个文件（soprano/alto/tenor/bass.wav）→ Execute；
   - `POST /mixes` → Execute，记下返回的 `mix_id`；
   - `GET /mixes/{mix_id}/segment` → 填 `mix_id`、`mute=soprano`、
     `start=441000`、`count=44100`（第 10 秒起 1 秒）→ Execute →
     点 **Download file** 即可得到可单独播放的 WAV；
   - `PUT /tracks/alto` 上传新录音后，再 `POST /mixes` 领新编号，对比同一
     选段：旧编号仍是旧录音，新编号已是新录音。

等效 curl：

```bash
curl -F "files=@soprano.wav" -F "files=@alto.wav" -F "files=@tenor.wav" \
     -F "files=@bass.wav" http://localhost:8000/tracks
MIX=$(curl -s -X POST http://localhost:8000/mixes | python -c 'import json,sys;print(json.load(sys.stdin)["mix_id"])')
curl -OJ "http://localhost:8000/mixes/$MIX/segment?mute=soprano&start=441000&count=44100"
curl -X PUT -F "file=@alto_new.wav" http://localhost:8000/tracks/alto   # 换轨
```

## 设计要点（对应需求）

| 需求 | 实现 |
| --- | --- |
| 短轨补静音、长度取最长轨 | 求和时读到文件尾即按 0 处理；`max_frames = max(各轨)` |
| 逐采样相加、求和后才限幅 | int32 累加器求和，最后 `clip(-32768, 32767)` |
| 只读该段、内存不随全曲增长 | `wave.setpos(start)` 定位后按 64K 采样一块流式读写；内存占用只与块大小有关（< 1 MB），与曲长无关 |
| 换轨失败继续用原轨 | 先写暂存文件并校验，全部通过才在原子和锁内切换；失败即删除暂存，状态不动 |
| 并发换轨都要生效 | 所有状态变更（换轨、领号）共用一把锁串行提交，`state.json` 原子替换写盘 |
| 新编号含新录音 | 领号在同一锁内对当前版本做快照 |
| 已发编号重启后不变 | 音轨按 `tracks/<声部>/<版本>.wav` 不可变保存、永不覆盖删除；编号→版本映射持久化在 `state.json` |

## 自测情况

`pytest tests/ -q`：**14 项全部通过**，覆盖——

- 上传校验（>8 轨、采样率不一致、立体声、8 位、非 WAV、重名 → 400 且不落盘）
- 选段求和、短轨补静音、求和后限幅（±溢出各一例）、`count` 截断、416/422/404
- 300 万采样长曲的中段取数（验证按采样号定位读取）
- 换轨：新编号用新录音、旧编号不变；四种非法换轨均被拒且原轨保留
- 重启（新进程读同一数据目录）后已发编号取段字节一致
- 真实 HTTP 服务下：两个声部并发换轨各 5 次全部生效，同时团员反复取段
  结果始终定格在领号时的录音

另用 uvicorn 实跑 + curl 走通完整流程：上传 4 轨 → 领号 → 下载中段选段
（与源轨逐采样比对一致）→ 换 alto → 新旧编号各自正确 → 立体声换轨被拒 →
新进程重启后两个编号字节一致。

## 已知限制 / 未完成

- **单进程单 worker**：状态锁在进程内。多副本部署需要外部锁/共享存储，未实现。
- 仅接受标准 PCM（format 1）WAV；WAVE_FORMAT_EXTENSIBLE 等变体未支持。
- 旧版本音轨文件为已发编号永久保留，磁盘只增不减，未做垃圾清理。
- 无鉴权/配额；上传大小未设上限（FastAPI 默认）。
- "内存不随全曲增长"由分块流式设计保证（常量块 64K 采样），未附自动化
  内存基准测试。
- 本交付环境无容器运行时，`docker compose up` 未实际执行；Compose/Dockerfile
  已经静态核对，等价的 uvicorn 启动路径（`app.asgi:app` + `DATA_DIR`）已实测。
