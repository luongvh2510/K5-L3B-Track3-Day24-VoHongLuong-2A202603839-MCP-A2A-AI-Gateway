# Architecture Record · Day 24 · Track 3

Tài liệu mô tả thiết kế hệ thống multi-agent điều tra khiếu nại thương mại điện tử trong `src/student_agent/workflow.py`, phối hợp với hạ tầng `ResilientGateway`, `LLMGateway`, `TraceWriter` và MCP Evidence Gateway (`day24 mock-server`).

## 1. System overview

Hệ thống xử lý tuần tự từng case trong `case-set.json` (100 case), theo kiến trúc **Coordinator → Specialist Agents → Verifier** với ranh giới quyền gọi tool chặt chẽ:

```text
inputs/<case_id>.json
   │
   ▼
day24 run (CLI) ── emit case_received ──► Coordinator (workflow.py)
                                             │  ├─ (tùy chọn) LLMGateway -> rule fallback
                                             │  ├─ task_assigned ──► Specialist Agents:
                                             │  │     • order-agent    (get_order, get_order_items, get_seller)
                                             │  │     • refund-agent   (get_refunds)
                                             │  │     • payment-agent  (get_payments)
                                             │  │     • shipment-agent (get_shipment)
                                             │  │     • policy-agent   (get_policy)
                                             │  │        │
                                             │  │        ▼
                                             │  │   ResilientGateway (idempotency · retry · timeout)
                                             │  │        │  MCP Streamable HTTP + Bearer MCP_API_KEY
                                             │  │        ▼
                                             │  │   MCP Evidence Gateway (day24 mock-server)
                                             │  │        │
                                             │  │        ▼
                                             │  │   EvidenceLedger ──► emit tool_result_consumed,
                                             │  │                      policy_decided, handoff
                                             │  └─ draft output + observed entities
                                             ▼
                                          VerifierAgent (không gọi MCP tool)
                                             │  ├─ kiểm 7 invariant trước khi chốt
                                             │  ├─ sai invariant -> hạ cấp insufficient_evidence
                                             │  └─ emit verification_completed
                                             ▼
day24 run (CLI) ◄── validate JSON Schema ── outputs/<case_id>.json
   │                emit case_finalized ──► traces/trace.jsonl
   └──────────────► ghi thống kê ─────────► results/runs.csv
```

Nguyên tắc cốt lõi:
- Mọi dữ liệu nghiệp vụ chỉ được lấy qua `ResilientGateway` (MCP); code học viên không bao giờ đọc trực tiếp tệp dữ liệu của server.
- Lời khiếu nại của khách hàng chỉ dùng để định tuyến ưu tiên ban đầu; mọi kết luận (`primary_issue`, `recommended_refund_brl`, `responsible_parties`, `data_conflicts`) được suy diễn xác định từ evidence trả về bởi MCP và nội dung `get_policy`.

## 2. Agent ownership

Mỗi specialist kế thừa `_BaseAgent` với tập `allowed_tools` cố định; nếu có lời gọi ngoài tập quyền sẽ ném `PermissionError` ngay trước khi chạm gateway.

| Actor | Input | Trách nhiệm & quyền gọi tool | Output / handoff |
| --- | --- | --- | --- |
| `coordinator` | `case` JSON (`case_id`, `referenced_order_ids`, `customer_message`, `received_at`) | **Không gọi MCP tool.** Phân loại ý định khiếu nại (ưu tiên luật từ khóa xác định; nếu bật `LLM_PROVIDER` thì đi qua `LLMGateway` kèm rule fallback), điều phối thứ tự gọi specialist theo trạng thái đơn đã xác minh, tổng hợp draft output theo schema `day24-l3a-output-v2`. | Phát `task_assigned` tới specialist; chuyển draft + `EvidenceLedger` + `observed_entities` cho `verifier`. |
| `order-agent` | `case_id`, `order_id`, cờ `fetch_sellers` | Quyền tool: `get_order`, `get_order_items`, `get_seller`. Xác minh đơn tồn tại hay không (`found=false`), đọc `order_status`, `customer_id`, danh sách item (`price`, `freight_value`, `shipping_limit_date`, `seller_id`), chỉ gọi `get_seller` khi đơn `unavailable` thực sự có item. | `tool_result_consumed` + `handoff` với mã `ORDER_NOT_FOUND`, `ORDER_CANCELED`, `ORDER_UNAVAILABLE`, `ORDER_DELIVERED`, `ORDER_ITEMS_FOUND`, `ORDER_ITEMS_EMPTY`. |
| `payment-agent` | `case_id`, `order_id`, tùy chọn `items_total` | Quyền tool: `get_payments`. Tính tổng `captured_total`, kiểm tra trùng lặp capture (cùng `authorization_id` và cùng `payment_value` theo thứ tự `payment_sequential`), kiểm tra thu thừa (`captured_total - items_total > 0.01`) và thanh toán nhiều phần hợp lệ (`valid_split_payment`). | `tool_result_consumed` + `handoff` với mã `DUPLICATE_CAPTURE`, `PAYMENT_OVERCHARGE`, `VALID_SPLIT_PAYMENT`, `PAYMENTS_CAPTURED`, `NO_CAPTURED_PAYMENT`. |
| `shipment-agent` | `case_id`, `order_id`, `order_data` | Quyền tool: `get_shipment`. Đọc ngày giao thực tế, ngày dự kiến, mốc bàn giao `handed_to_carrier_at`, `carrier_id`, phát hiện xung đột ngày giao giữa `order.order_delivered_customer_date` và `shipment.delivered_at`. | `tool_result_consumed` + `handoff` với mã `SHIPMENT_CONFLICT_DETECTED`, `SHIPMENT_FOUND`, `SHIPMENT_NOT_FOUND`. |
| `refund-agent` | `case_id`, `order_id` | Quyền tool: `get_refunds`. Kiểm tra xem đơn đã hủy đã có lệnh hoàn tiền hay chưa, tách trạng thái `pending` và `failed` cùng `refund_id`, `amount`, `expected_by`, `failure_reason`. | `tool_result_consumed` + `handoff` với mã `NO_REFUND_RECORD`, `REFUND_FAILED_FOUND`, `REFUND_PENDING_FOUND`, `REFUNDS_FOUND`. |
| `policy-agent` | `case_id`, `topic`, `decision_code` | Quyền tool: `get_policy` với 5 topic (`refund`, `late_delivery`, `refund_sla`, `payments`, `data_sources`). Tra cứu và áp dụng chính sách chính thức làm căn cứ cho số tiền hoàn, trách nhiệm và phân xử xung đột nguồn. | `tool_result_consumed`, `policy_decided` và `handoff` mang `evidence_refs` của chính sách. |
| `verifier` | `draft`, `case_id`, `EvidenceLedger`, `observed_entities` | **Không gọi MCP tool.** Kiểm tra độc lập 7 invariant (schema, provenance, entity scope, tổng tiền hoàn, nhất quán trạng thái/hành động/seller, xung đột nguồn, ngưỡng confidence). Hạ cấp về `insufficient_evidence` nếu có bất kỳ vi phạm nào. | `verification_completed` với mã `PASS` hoặc `DOWNGRADED_<VIOLATION>`, trả output cuối cho CLI. |

Các tool `get_customer` và `get_product` không được cấp cho specialist nào vì 11 loại vấn đề nghiệp vụ không phụ thuộc vào thành phố khách hàng hay khối lượng/danh mục sản phẩm; tránh gọi thừa giúp tăng độ chính xác evidence (`evidence` precision).

## 3. Giao tiếp giữa các agent

- **Message envelope & correlation**: Mọi giao tiếp trong một case dùng chung `case_id` và một thực thể `EvidenceLedger(case_id, trace)` cô lập theo từng case. Mỗi bước điều phối đi theo cặp sự kiện có thể quan sát trong `traces/trace.jsonl`:
  1. `coordinator` gửi `task_assigned(actor="coordinator", target=<specialist>, decision_code=...)`.
  2. Specialist gọi MCP qua `gateway.call(..., case_id=case_id)`, ghi `tool_result_consumed(actor=<specialist>, tool_name=..., evidence_refs=[ref])` vào `EvidenceLedger` và trace.
  3. Riêng `policy-agent` ghi thêm `policy_decided(actor="policy-agent", decision_code=..., evidence_refs=[ref])`.
  4. Specialist trả dữ liệu có cấu trúc kèm `evidence_ref` về `coordinator` và ghi `handoff(actor=<specialist>, target="coordinator", decision_code=..., evidence_refs=[...])`.
- **Điều kiện handoff và định tuyến**:
  - `order-agent` luôn chạy đầu tiên: nếu `found=false` → handoff `ORDER_NOT_FOUND` và kết thúc sớm với `insufficient_evidence` (không gọi thêm specialist khác).
  - `order_status == "canceled"` → giao `refund-agent`; nếu có bản ghi refund ở trạng thái `failed` hoặc `pending` thì giao `policy-agent("refund_sla")`, nếu không có refund nào thì giao `payment-agent` + `policy-agent("refund")` (giả định bộ dữ liệu không có bản ghi refund đã hoàn tất `completed` trên đơn đang khiếu nại).
  - `order_status == "unavailable"` → giao `order-agent` lấy item (giữ `items=[]` làm evidence hợp lệ, không đoán `seller_id`), sau đó giao `payment-agent` + `policy-agent("refund")`.
  - `order_status == "delivered"` → định tuyến theo ý định khiếu nại (`payment` → `order-agent` lấy items + `payment-agent` + `policy-agent("payments")`; `delivery` → `shipment-agent`, gọi `policy-agent("data_sources")` nếu có xung đột ngày giao, chỉ gọi thêm `order-agent` lấy items khi đơn thực sự giao trễ theo ngày lịch + `policy-agent("late_delivery")`; ý định mơ hồ `general` → nhánh `_handle_general_active` kiểm payment trước, nếu ra `unsupported_claim` mới kiểm tiếp delivery).
- **Timeout và chống vòng lặp**: Mỗi lời gọi MCP bị chặn bởi `call_timeout = 60.0s` và `max_attempts = 3` trong `ResilientGateway`. Luồng thực thi là một DAG tuyến tính hữu hạn không có chu trình: mỗi specialist chỉ được giao việc tối đa 1–2 lần theo nhánh xác định, không cho phép specialist tự giao việc ngược lại hay tự retry lặp vô hạn.
- **Bảo mật trace**: Không ghi `customer_message`, prompt, câu trả lời LLM, chain-of-thought hay PII vào trace; chỉ ghi các mã quyết định (`decision_code`), tên actor, tên tool và `evidence_refs`.

## 4. Evidence lifecycle

1. **Validate contract tại gateway**: `EvidenceGateway.call()` xác thực mọi phản hồi MCP theo `contracts/schemas/mcp-evidence-response-v1.schema.json` (`schema_version`, `evidence_ref`, `result_hash`, `domain`, `data`) trước khi trả về `ResilientGateway`.
2. **Idempotency & cô lập theo case**: `ResilientGateway` tính `idempotency_key(case_id, tool_name, arguments)` bằng SHA-256 có bao gồm `case_id`. Các lời gọi trùng trong cùng case dùng chung cache hoặc in-flight future; sau khi xong mỗi case, CLI gọi `gateway.forget_case(case_id)` để xóa sạch cache, đảm bảo evidence không bao giờ rò rỉ chéo case.
3. **Ghi nhận tiêu thụ và trích dẫn**: `EvidenceLedger.record()` lưu ánh xạ `evidence_ref → evidence`, phát đúng 1 sự kiện `tool_result_consumed` cho mỗi ref nhận được, và chỉ cho phép `EvidenceLedger.cite(ref)` những ref đã nằm trong `consumed_refs` của chính case đó.
4. **Bằng chứng vắng mặt (`found=false` / `items=[]`)**: Khi `get_order` trả `found=false` (ví dụ `L3A_MOCK_007`) hoặc `get_order_items` trả `items=[]` trên đơn `unavailable` (ví dụ `L3A_MOCK_005`), `evidence_ref` vẫn được ghi `tool_result_consumed` và trích dẫn vào `output.evidence_refs` làm bằng chứng chứng minh sự vắng mặt.
5. **Đối chiếu provenance khi đóng gói**: `day24 package` trích lọc các dòng bản ghi khớp `evidence_ref` đã trích dẫn (kèm `team` khớp `MCP_API_KEY`) vào `audit.jsonl` trong `submission/submission.zip` và từ chối mọi ref giả lập (`ev_SIM_`) hoặc không có trong audit.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event / decision code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 (chuỗi lỗi thực tế từ server: `503 service unavailable, try again`) | Có: tối đa 3 lần (`max_attempts=3`), exponential backoff (`base_delay=0.5s`, `max_delay=8.0s`, `jitter=0.25`), `call_timeout=60s` trong `resilience.py` | Hết 3 lần thử ném `GatewayError(transient)`; CLI bắt lỗi và ghi output `insufficient_evidence` / `needs_investigation`, hoàn 0 BRL, confidence 0.2 (`fallback.py`), các case còn lại vẫn tiếp tục | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Entity not found tại nguồn (`found=false` trong data hoặc lỗi `not_found`) | Không: phản hồi `found=false` là evidence hợp lệ; lỗi `ErrorKind.NOT_FOUND` được negative-cache theo idempotency key | `order-agent` handoff `ORDER_NOT_FOUND`, chốt `insufficient_evidence` (`confidence=0.3`) trích dẫn chính ref `found=false`; hoặc CLI fallback nếu raise `GatewayError(not_found)` | `handoff` (`ORDER_NOT_FOUND`), `verification_completed` (`PASS` hoặc `FALLBACK_TOOL_NOT_FOUND`) |
| Response sai evidence contract (`ContractError` / `ValueError`) | Không (`ErrorKind.INVALID_RESPONSE`) | Ném `GatewayError(invalid_response)`, không dùng dữ liệu hỏng; CLI ghi fallback `insufficient_evidence` | `verification_completed`, `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover sang provider kế tiếp kèm `CircuitBreaker` (`threshold=3`, `cooldown=30s`) trong `llm_gateway.py` | Rule fallback bắt buộc (`classify_complaint_intent`); kết quả fallback không được cache | Không trace prompt hay output LLM |
| Source conflict (`order.order_delivered_customer_date != shipment.delivered_at`) | Không (đây là mâu thuẫn nghiệp vụ giữa hai nguồn hợp lệ) | `shipment-agent` handoff `SHIPMENT_CONFLICT_DETECTED`; `coordinator` giao `policy-agent` gọi `get_policy(topic="data_sources")`, chọn nguồn có thẩm quyền (`shipment`), ghi bản ghi vào `data_conflicts`, hạ `confidence` từ `0.95` xuống `0.85` | `handoff` (`SHIPMENT_CONFLICT_DETECTED`), `policy_decided` (`PREFER_SHIPMENT_DELIVERY_DATE`), `verification_completed` (`PASS`) |
| Invalid specialist result (vi phạm invariant của `VerifierAgent` hoặc gọi tool trái quyền) | Không | Gọi tool ngoài `allowed_tools` ném `PermissionError` để phát hiện lỗi lập trình ngay. Mọi draft sai invariant (lệch tổng tiền, ref chưa tiêu thụ, entity ngoài dữ liệu quan sát, thiếu seller hoặc thiếu policy phân xử xung đột) bị `VerifierAgent` hạ cấp về `insufficient_evidence` / `needs_investigation`, hoàn 0 BRL, confidence `0.25`, giữ lại các ref hợp lệ đã nhận | `verification_completed`, `DOWNGRADED_<VIOLATION>` với `attributes={"passed": False, "violation_count": N}` |

Kiểm thử offline: `day24 simulate` và `pytest -q` (xem `docs/resilience.md`). Retry luôn có giới hạn và idempotent; không bao giờ biến dữ liệu thiếu thành suy đoán.

## 6. Verification invariants

Trước khi finalize mỗi case, `VerifierAgent.verify()` kiểm tra độc lập 7 nhóm bất biến (không gọi MCP tool):

1. **Schema & định danh case**: `schema_version == "day24-l3a-output-v2"` và `draft["case_id"] == case_id`.
2. **Evidence ownership & trace linkage**: `evidence_refs` khác rỗng và mọi `evidence_ref` phải nằm trong `ledger.consumed_refs` (đã nhận từ MCP và đã phát `tool_result_consumed` trong chính case này).
3. **Entity scope**: Mọi mã trong `affected_entities` (`order_ids`, `item_ids`, `seller_ids`, `payment_references`, `shipment_ids`) phải là tập con của `observed_entities` thực sự trích xuất từ phản hồi MCP của case này.
4. **Financial totals**: `currency == "BRL"`, `recommended_refund_brl >= 0`, và `|sum(line.amount_brl) - recommended_refund_brl| <= 0.01`.
5. **Status / refund / action consistency**:
   - `case_status == "no_action"` → `recommended_refund_brl == 0.0`, `refund_lines == []`, và không có mã hành động chứa `REFUND`.
   - `case_status == "action_required"` → `resolution_actions` khác rỗng.
   - `primary_issue == "insufficient_evidence"` → `case_status == "needs_investigation"`, `recommended_refund_brl == 0.0`, `refund_lines == []`.
   - Không có phần tử trùng lặp trong `resolution_actions`.
6. **Seller responsibility & data conflicts**:
   - Mọi `responsible_parties` có `party_type == "seller"` bắt buộc có `party_id` khác rỗng và nằm trong `affected_entities.seller_ids`; nếu `primary_issue == "late_delivery_seller"` bắt buộc có ít nhất một bên `seller`.
   - Mọi bản ghi `data_conflicts` phải có `len(sources) >= 2`, `selected_source in sources`, và `policy_topics_consumed` phải chứa `"data_sources"`.
7. **Confidence bounds**: `0.0 <= confidence <= 1.0`; các case `insufficient_evidence` phải có `confidence <= 0.4` (mức mặc định `0.3` cho `found=false`, `0.25` khi verifier hạ cấp, `0.2` khi CLI fallback); các case có `data_conflicts` đặt `0.85`; các case đủ bằng chứng nhất quán đặt `0.95`.

## 7. Reproducibility

- **Môi trường & phụ thuộc**: Python 3.13 (yêu cầu `>=3.11`), cài đặt từ `pyproject.toml` bằng `python -m pip install -e ".[dev]"` (`mcp>=2,<3`, `httpx2>=2,<3`, `jsonschema[format]>=4.25,<5`, `python-dotenv>=1.1,<2`, `pytest>=8.4,<9`, `ruff>=0.12,<1`).
- **Chế độ suy luận & mã phiên bản**: Chạy mặc định ở chế độ rules-only (`LLM_PROVIDER=` để trống trong `.env`, xác định 100%, không dùng random seed trong logic quyết định); có hỗ trợ tùy chọn Anthropic qua `llm_gateway.py` với `LLM_TIMEOUT_SECONDS=120`. Mã băm code chạy thí nghiệm và lần chạy nộp bài: `workflow_sha = 4d9f34d5d9cb`.
- **Concurrency & giới hạn tài nguyên**: `day24 run` xử lý tuần tự 100 case trên CPU (không cần GPU, concurrency = 1 case tại một thời điểm); mỗi lần chạy không lỗi (`fault=0`) hoàn tất trong ~10 giây với 352 lời gọi MCP local; lần chạy `--fault-rate 0.2` mất ~55–90 giây do exponential backoff.
- **Lệnh tái lập đầy đủ** (không ghi API key vào repo; đặt `MCP_API_KEY` và `MCP_ENDPOINT` trong `.env` local):
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts\download_data.ps1
  .\.venv\Scripts\ruff.exe check .
  .\.venv\Scripts\pytest.exe -q
  # Terminal 1: .\.venv\Scripts\day24.exe mock-server [--fault-rate 0|0.05|0.2]
  # Terminal 2:
  .\.venv\Scripts\day24.exe run --note "final"
  .\.venv\Scripts\day24.exe validate
  .\.venv\Scripts\day24.exe package
  .\.venv\Scripts\day24.exe verify --mssv 2A202603839
  ```
