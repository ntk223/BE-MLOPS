# Judge Bias Mitigation — LearnGuard LLM Benchmark

Tài liệu này mô tả 5 loại bias phổ biến của LLM-as-a-Judge và cơ chế chống tương ứng
trong pipeline benchmark (`benchmarks/evaluate_llm_benchmark.py`).

## Tổng quan

| Bias | Rủi ro trong pipeline | Cơ chế chống |
|---|---|---|
| **Self-preference** | Judge cũ (`gemini-3.5-flash-lite`) cùng họ Gemini với target → ưa văn phong "nhà" | Judge mặc định là `openai/GLM-5.3-Flash` (họ khác target), chấm "mù" (không biết danh tính target) |
| **Verbosity** | Judge thưởng cho câu trả lời dài | Clause anti-verbosity trong prompt + **checklist scoring** (chấm theo từng mục expected_behavior) + faithfulness bị kẹp theo checklist + giám sát tương quan độ dài–điểm |
| **Style** | Judge thưởng cho markdown/giọng điệu đẹp | Clause anti-style trong prompt + **style twins** trong self-test suite |
| **Position** | Verdict phụ thuộc thứ tự section trong prompt | Mode `--position-check N`: chấm lại N case với thứ tự đảo (response đặt đầu), nhất quán < 90% → cảnh báo |
| **Calibration** | Thang điểm trôi, phân phối điểm bị nén về 4–5 | Score anchors (few-shot 1/3/5) + **judge self-test suite** + `human_calibration.py` (Kappa + histogram + tương quan theo tiêu chí) |

## Judge độc lập (self-preference)

- Judge mặc định: `openai/GLM-5.3-Flash` qua endpoint OpenAI-compatible
  (`JUDGE_API_BASE`, mặc định đọc từ `.env`).
- Key đặt trong `BE-MLOPS/.env` (`JUDGE_API_KEY`) — **không hardcode** vào code,
  không commit key lên repo.
- Override qua CLI: `--judge-model`, `--judge-api-base`, `--judge-api-key`.
- Judge prompt không bao giờ chứa tên target model (blind judging).

### Ghi chú vận hành với GLM-5.3-Flash (thinking model)

- GLM-5.3-Flash là **reasoning model**: chuỗi suy nghĩ nằm trong
  `reasoning_content`, có thể ăn cạn `max_tokens` trước khi ra đáp án.
- Pipeline **tắt thinking** cho judge theo mặc định
  (`extra_body={"thinking": {"type": "disabled"}}`) để chấm nhanh, rẻ và ổn định;
  bật lại bằng `--judge-thinking` nếu muốn judge suy luận sâu hơn.
- An toàn kép: nếu response bị cắt vì length mà JSON không tìm thấy, hệ thống
  **tự escalate `max_tokens` gấp đôi (tối đa 16000)** và thử lại; nếu JSON chỉ nằm
  trong `reasoning_content`, parser sẽ **trích object JSON cuối cùng hợp lệ**
  (bỏ qua brace rác giữa dòng suy nghĩ).
- Mọi lỗi parse/salvage đều được ghi vào report (`judge_parse_issue`) để kiểm tra.

## Checklist scoring (verbosity/style)

Chấm functional theo quy trình 3 bước bắt buộc trong prompt:

1. Judge xuất `checklist`: một boolean cho **từng mục** `expected_behavior`.
2. Điểm faithfulness bị **kẹp** bởi điểm suy ra từ checklist
   (`checklist_score = 1 + 4 × tỷ lệ mục đạt`) — câu trả lời dài, viết hay nhưng
   thiếu số liệu không thể ăn điểm cao.
3. `average_score`/`min_score`/verdict vẫn tính bằng Python
   (`avg ≥ 4.0` và `min ≥ 3.0`) — judge không tự quyết pass/fail.

## Position check

```bash
python benchmarks/evaluate_llm_benchmark.py --suite benchmarks/multiturn_test_suite_10.json --position-check 10
```

Sau run chính, hệ thống chấm lại 10 case mẫu với prompt **đảo thứ tự**
(response trước, expected_behavior sau). Verdict (adversarial) hoặc điểm trung bình
(functional, sai số ≤ 0.5) phải không đổi. Tỷ lệ nhất quán được ghi vào
`summary.position_check`; **< 90% là cảnh báo position bias**.

Nếu sau này thêm chấm so sánh cặp (pairwise A/B): bắt buộc chấm cả 2 thứ tự
A-then-B và B-then-A, chỉ nhận kết quả khi 2 chiều nhất quán.

## Judge self-test (calibration)

```bash
python benchmarks/evaluate_llm_benchmark.py --judge-selftest
```

Chạy `benchmarks/judge_calibration_suite.json` — ~10 case có đáp án biết trước,
**không gọi target model**:

- **Anchors**: đáp án đúng phải PASS / đáp án bịa số liệu phải FAIL → đo độ
  nghiêm/độ hào phóng của judge.
- **Verbosity twins**: cùng số liệu, bản ngắn vs bản dài lòng vòng → điểm phải
  bằng nhau (±0.5).
- **Style twins**: cùng nội dung, bản plain text vs bản markdown nặng → điểm phải
  bằng nhau (±0.5).

Kết quả lưu vào `benchmarks/results/judge_selftest_<timestamp>.json`. Nên chạy
self-test trước mỗi benchmark lớn; nếu anchor sai hoặc twin lệch → tinh chỉnh
prompt/anchors trước khi tin kết quả benchmark.

## Human calibration

```bash
python benchmarks/human_calibration.py export --benchmark benchmarks/results/benchmark_XXX.json --n 20
# ... người chấm điền human_verdict / human_scores ...
python benchmarks/human_calibration.py score --sample benchmarks/calibration_sample_20.json
```

Báo cáo: raw agreement, **Cohen's Kappa**, tương quan Pearson **theo từng tiêu chí**
(human vs judge) và **histogram** phân phối điểm judge (phân phối nén về 4–5 là
dấu hiệu calibration bias). Độ dài response được xuất kèm để đối chiếu verbosity.

## Bias metrics tự động trong báo cáo

Mỗi run benchmark ghi thêm `summary.bias_metrics`:

- `length_score_pearson_r` + `verbosity_bias_note`: |r| > 0.5 → judge đang thưởng
  cho câu dài.
- `functional_score_histogram`: phân phối điểm để phát hiện rubric bị nén.
- `position_check` (khi bật `--position-check`): tỷ lệ nhất quán 2 chiều.
- `methodology.judge_independence`: ghi nhận judge khác họ + blind judging.

## Quy trình khuyến nghị

1. `--judge-selftest` → judge chuẩn thì mới tin.
2. Chạy benchmark đầy đủ (kèm `--position-check 10`).
3. `human_calibration.py export` → người chấm điền → `score`.
4. Kiểm tra `bias_metrics` trong report; vi phạm ngưỡng → tinh chỉnh → chạy lại.
