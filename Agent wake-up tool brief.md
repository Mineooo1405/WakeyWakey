# Agent wake-up tool: brief

Dec 9, 2026 · @Nguyen

## Vấn đề

Coding agent không tự biết khi một script trong queue bị lỗi, bị treo (stall) hay đã chạy xong. Người dùng phải tự gọi agent dậy thì agent mới đi đọc log và phát hiện lỗi. Nếu để agent tự poll (`sleep 30 && check`) thì tốn token, làm rác context và đánh thức model nhiều lần mà không có gì mới.

Kinh nghiệm thực tế (DenseAnalysis, 7–9/12/2026, GitHub Copilot trên server 4× RTX 3090): gần như mọi lần kẹt đều do **lỗi cấu hình agent không tự phát hiện**, không phải do agent không biết job đã xong. Mỗi lần như vậy agent phải đọc lại log dài, và chính việc đó tốn context nhất. Vì vậy công cụ cần làm hai việc: đánh thức agent đúng lúc, và đưa cho agent một bản tóm tắt lỗi đủ ngắn để hành động ngay.

## Danh sách lỗi thật (test case cho bộ phân loại)

Rút từ queue DenseAnalysis (watcher `queue_behind_e6.sh`, decision log D-1xx đến D-212). Mỗi dòng là một loại lỗi công cụ nên tự nhận ra và tóm tắt.

| Lỗi | Dấu hiệu trong log | Hậu quả |
| --- | --- | --- |
| HF cache sai cấp (`/hf` thay vì `/hf/hub`), lặp 3 lần ở 3 launcher | `OfflineModeIsEnabled`, `LocalEntryNotFoundError`, chết ở giây \~120 | 9 arm ctr2 fail, eval chết sau 2.7 giờ |
| Thiếu `refs/main` trong HF cache | model không resolve offline | smoke test fail |
| OOM | `torch.cuda.OutOfMemoryError ... Tried to allocate 512 MiB` | e5-large smoke fail 2 lần |
| Cache thư mục rỗng | `FileNotFoundError ... dataset_info.json` | 9 arm fail ở giây 120 |
| Glob sai tên / 0 match | `0 document caches match ...; expected exactly one` | 8 rank job fail |
| `ready()` kiểm tra sai file (thư mục thay vì checkpoint, hoặc chính output của job) | job PENDING mãi, hoặc launch khi input chưa có | job kẹt hoặc chết |
| `deps_of` chỉ lan truyền lỗi, không giữ job chờ | job launch trước dependency | eval chết lặp lại |
| Dòng `skipped_upstream` cũ không được xoá | job không bao giờ chạy lại | interp\_eval bị bỏ qua |
| Case pattern che nhau trong bash (`ctr2_*` nuốt `ctr2_eval`) | job chạy sai lệnh | sai kết quả |
| Restart watcher launch lại job đang chạy | container trùng | giết mất 1 run |
| `docker --gpus device=0,1,2,3` bị parse như CSV | lỗi docker | job 4 card không chạy |
| Guard trùng lặp (α = 0 bằng chính zero-shot) | guard từ chối, exit 1 | eval phía sau bị skip |
| Script thiếu bước (train xong không encode) | không có cache để rank | 8 encode phải thêm tay |
| Terminal của agent bị treo (PowerShell here-string, vòng lặp chờ) | lệnh không trả output | agent mất khả năng kiểm tra |
| Wall time bị lượng tử hoá theo chu kỳ poll 120 s | 3 run cùng 725 s | gây nghi ngờ seed trùng |

## Công cụ đã có và khoảng trống

Phần "báo khi job xong" đã có nhiều người làm. Khoảng trống là báo cho **agent** kèm bản tóm tắt lỗi, không chỉ báo cho người.

| Công cụ | Làm gì | Thiếu gì |
| --- | --- | --- |
| [codex-monitor](https://glama.ai/mcp/servers/naowalrahman/codex-monitor) | MCP server, agent tạo monitor nền và chờ job xong mà không poll | không phân loại lỗi, không có queue phụ thuộc |
| [agent-resume](https://glama.ai/mcp/servers/aup84sq53y) | chờ việc nền rồi resume đúng session CLI agent | chỉ chờ và resume, không tóm tắt lỗi |
| [waitbus](https://raw.githubusercontent.com/astrogilda/waitbus/HEAD/README.md) | bus cục bộ, mọi tool nghe được khi agent, CI, container xong hoặc fail | phát sự kiện, không chẩn đoán |
| [Pushary](https://www.producthunt.com/p/pushary/pushary-2), ntfy, [agent-notifier](https://github.com/Kipung/AgentNotify) | push lên điện thoại khi agent xong hoặc lỗi | báo cho người, agent vẫn ngủ |
| [Copilot hooks](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-hooks-reference) | `agentStop` có thể chặn và ép agent tiếp tục; VS Code và Copilot CLI dùng chung định dạng hook | là cơ chế, không phải công cụ |

Đã tra nhanh ngày 9/12/2026, chưa thử cái nào.

## Thiết kế đề xuất

Lõi không phụ thuộc harness, gồm bốn phần. Adapter cho từng harness nằm ngoài lõi.

1. **Queue khai báo theo artefact.** Mỗi job khai báo input (file phải tồn tại và hợp lệ, ví dụ `epoch=9-step=*.ckpt`), output nó ghi cuối cùng, và tài nguyên (GPU, ceiling thời gian). Job chạy khi input sẵn sàng, không dựa vào việc job trước "done". Có `--dry-run` bắt buộc trước mọi thay đổi queue, restart theo pid, kiểm tra launch trùng sau restart. `queue_behind_e6.sh` là bản nháp của phần này.
2. **Bộ phân loại lỗi.** Đọc exit code, log tail, nvidia-smi, thời gian log không đổi. Gán nhãn: OOM, offline cache miss, file/cache thiếu, glob 0 hoặc nhiều match, stall (log đứng yên N phút), timeout, guard từ chối, dependency chưa sẵn sàng. Mỗi nhãn có luật nhận dạng (regex + điều kiện) học từ bảng lỗi ở trên.
3. **Bản tóm tắt (digest).** Gửi cho agent vài trăm token: job, nhãn lỗi, dòng lỗi chính, 20 dòng log cuối, biến môi trường liên quan (ví dụ `HUGGINGFACE_HUB_CACHE`), artefact đã có và còn thiếu, các job phía sau bị ảnh hưởng. Không bao giờ đưa secret hay token vào digest.
4. **Đánh thức agent**, ba cơ chế, tuỳ harness hỗ trợ:
   - Tool MCP chặn chờ (`wait_for_event`): agent gọi một lần, tool trả về khi có sự kiện; không tốn token khi chờ. Dễ mang sang harness khác nhất. Nếu harness cắt tool call sau vài phút, tool trả "still waiting" để agent gọi lại.
   - Hook giữ agent lại (kiểu `agentStop` của Copilot): chặn kết thúc lượt cho đến khi có sự kiện.
   - Resume từ bên ngoài: watcher gọi CLI của harness ở chế độ headless, mở lại session với digest làm tin nhắn. Cứu được trường hợp session đã đóng.

Kèm một **resume packet**: trạng thái queue, quyết định gần nhất, việc đang dở, để session mới hiểu ngay mà không cần handoff tay.

Adapter dự kiến: DeepSeek harness (chuyển sang sắp tới), Copilot (VS Code, CLI), Claude Code, Codex.

## MVP và cách thu hút người dùng

Mục tiêu: một nghìn sao. Nhóm người dùng đầu tiên là người làm ML research chạy job dài với coding agent.

- [ ] Một lệnh là dùng được, không cần config: `wake run -- python train.py`.
- [ ] Chạy được với nohup, docker và Slurm; watcher chạy trên máy remote qua SSH.
- [ ] Bộ phân loại lỗi với các nhãn trong bảng lỗi, có test từ log thật.
- [ ] Tool MCP `wait_for_event` làm cơ chế đánh thức mặc định.
- [ ] Adapter đầu tiên cho DeepSeek harness, sau đó Copilot và Claude Code.
- [ ] README mở đầu bằng GIF: script OOM → agent tự dậy → giảm batch → chạy lại thành công.
- [ ] Trang so sánh ngắn với codex-monitor, agent-resume, waitbus: chỉ rõ phần phân loại lỗi và digest là khác biệt.

## Câu hỏi mở và thời điểm

- DeepSeek harness hỗ trợ cơ chế nào: MCP, hook khi agent kết thúc lượt, hay resume headless? Đây là việc cần kiểm tra đầu tiên.
- Timeout của tool call MCP ở từng harness là bao lâu? Quyết định cách thiết kế `wait_for_event`.
- Watcher chạy ở đâu: trên server GPU (gần log) hay máy local (gần agent)? Nếu trên server thì cần kênh đẩy sự kiện về máy local.
- Luật phân loại viết tay (regex) hay cho một model nhỏ đọc log? Bắt đầu bằng regex, đo độ phủ trên bộ lỗi thật.
- Bảo mật: digest không được chứa mật khẩu, API key, token; resume từ bên ngoài phải tôn trọng quyền mà người dùng đã cấp cho agent.

Thời điểm: bắt đầu code sau deadline SIGIR (21/1/2027). Trước đó chỉ giữ lại log, decision log và script queue làm bộ test case.
