# Cập nhật dự đoán từ hồ sơ sinh viên

Cố vấn chọn **Tính lại qua ML**, xem điểm/phiên bản hiện tại và kết quả mới, rồi xác nhận lưu. Không huấn luyện lại và không gọi LLM. Dữ liệu đầu vào lấy từ snapshot tuần 4 do quản trị cấu hình; trình duyệt không gửi điểm hoặc đặc trưng tự nhập.

## Cấu hình và triển khai

1. Cài phiên bản mới của cả `backend`, `frontend` và `ml-data`.
2. Chạy `alembic upgrade head` trong backend để tạo `prediction_rescores`. Migration không thay đổi cấu trúc `ml_predictions`.
3. Cấu hình backend (đường dẫn tương đối bên dưới tính từ `ML_REPO_DIR`):

```dotenv
ML_REPO_DIR=/path/to/ml-data
ML_RESCORE_PYTHON=.venv/bin/python
ML_RESCORE_SNAPSHOT=artifacts/feature_snapshot_m2/snapshot.parquet
ML_RESCORE_TRAINING_SNAPSHOT=artifacts/feature_snapshot_m2/snapshot.parquet
ML_RESCORE_MODEL_DIR=/path/to/published/model
ML_RESCORE_PREPROCESSING_DIR=artifacts/preprocessing-runs/local-pre-v1
```

`ML_RESCORE_MODEL_DIR` là mô hình phục vụ được quản trị chọn rõ ràng; không tự chọn mô hình đứng đầu benchmark hoặc tự phát hành. Các artifact cần ở vị trí tin cậy do máy chủ quản lý. Thiếu cấu hình trả 503, không tự chuyển dữ liệu minh họa. Restart backend sau khi cấu hình.

`ML_RESCORE_SNAPSHOT` là bản dữ liệu đầu vào hiện tại. Nếu cập nhật dữ liệu tuần 4, trỏ biến này tới snapshot mới đã qua quy trình kiểm tra; giữ `ML_RESCORE_TRAINING_SNAPSHOT` là bản gốc để xác minh nguồn gốc của mô hình/bộ xử lý. Không fit lại bộ xử lý trên dữ liệu mới. Cả hồ sơ và dữ liệu phục vụ phải có mốc ngày 27. Nạp dữ liệu CSV/LMS mới vào snapshot thuộc quy trình dữ liệu hiện có; nút không tự thu thập LMS hoặc cho sửa biến nhân khẩu.

## API và tính nhất quán

- `POST /predictions/{module}/{presentation}/{key}/rescore`: chạy subprocess `python -m learnguard.ml.rescore`, chờ tối đa 60 giây, lưu bản xem trước có UUID. Chưa sửa dự đoán hiện tại.
- `POST .../rescore/{request_id}/confirm`: chỉ người tạo bản xem trước được xác nhận; hiệu lực 15 phút. Khóa dòng dự đoán và request trong PostgreSQL, kiểm dấu vân tay toàn bộ dự đoán cũ và mã toàn vẹn artifact trước khi lưu. Xác nhận lặp cùng UUID không tạo thêm lịch sử hoặc ghi đè kết quả mới hơn.
- `GET .../rescores`: tối đa 20 lượt xác nhận gần nhất, có điểm trước/sau, mô hình, dữ liệu, người lưu và thời điểm.

Xác nhận ghi dự đoán hiện tại, trạng thái request, nhật ký, dấu `prediction_stale` của các tóm tắt cũ và lưu trữ phiên chat đang hoạt động trong cùng giao dịch. Lịch sử giữ nguyên bản trước/sau; không tự chạy lại LLM. Tóm tắt cũ vẫn đọc được, nút duyệt bị chặn cho đến khi tạo lại. Tóm tắt mới lưu `prediction_run_id` để phát hiện khác biệt khi đọc lại, kể cả khi ML cập nhật lúc LLM đang chạy.

Mã 409: dữ liệu/mô hình đã đổi, bản xem trước hết hạn hoặc mốc dữ liệu không phù hợp. 403: xác nhận request của người khác. 429: quá 5 bản xem trước/người trong một phút (kiểm trên DB). 503/504: thiếu artifact, suy luận lỗi hoặc quá hạn. Lỗi suy luận không làm thay đổi dự đoán hiện tại. Mã nguồn không ghi credential, đường dẫn riêng hoặc mã sinh viên gốc vào phản hồi lỗi.

## Thay đổi hợp đồng sở hữu dữ liệu

Ngoại lệ có phạm vi cho hợp đồng chỉ đọc: `SQLMLPredictionRepository` vẫn chỉ đọc; `RescoringService.confirm` được phép cập nhật đúng một dòng hiện hữu bằng kết quả do worker ML tạo trên máy chủ, sau xác nhận và kiểm tra đồng thời. Không nhận feature/score/model path từ client, không INSERT/DELETE hay DDL trên `ml_predictions`. Batch pipeline vẫn sở hữu schema và phát hành mô hình. Backend sở hữu bảng lịch sử `prediction_rescores`. Đây là thay đổi hợp đồng cần áp dụng đồng bộ giữa ba repo.

## Kiểm tra

- Backend: `PYTHONPATH=tests .venv/bin/python -m unittest test_rescoring -v` (SQLite biệt lập, một ca dùng artifact XGBoost local nếu có).
- ML: `.venv/bin/python -m pytest tests/test_rescore.py -q` (suy luận thật, tính xác định, mốc thời gian, dữ liệu phục vụ cập nhật; bỏ qua nếu không có artifact local).
- Frontend: `npm test` và `npm run build` (xem trước không ghi, xác nhận lặp, xung đột, ánh xạ API, thiếu dữ liệu).
- Demo UI: `VITE_USE_MOCK=true VITE_USE_MOCK_AUTH=true`. Bản xem trước ghi rõ chưa gọi ML thật, điểm giữ nguyên; lịch sử demo chỉ tồn tại trong phiên trang và mất khi reload. Chế độ thật lưu DB bền vững.

## Kết quả kiểm thử đã lưu (04/12/2026)

Nhóm hồi quy backend: 60 ca; PostgreSQL 16 tạm: 14 ca; ML thật: 3 ca; frontend:
8 suite và build đều đạt. Các nhóm có giao nhau, không cộng thành tổng test
toàn dự án. SQLite kiểm logic/rollback; PostgreSQL kiểm migration và khóa dòng
thật khi hai lượt xác nhận cạnh tranh hoặc thử lại cùng request. Một ca API
gọi XGBoost local và xác nhận lưu vào DB thử; kiểm UI dùng dữ liệu mock.

Tái hiện PostgreSQL riêng bằng `tests/test_rescoring_postgres.py`, biến
`ML_RESCORE_TEST_PG_DSN` chỉ chấp nhận DB `rescore_test`, user `rescore_test`,
host `127.0.0.1`, cổng `55439`. Fixture xóa dữ liệu trong DB thử trước mỗi ca;
không trỏ vào DB vận hành. Sau kiểm thử, container tạm đã được xóa.
