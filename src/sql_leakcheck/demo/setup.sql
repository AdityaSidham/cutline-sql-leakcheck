-- 2024-01-01 is a Monday. Both predictions are made on Tuesday at 09:00.
CREATE TABLE training_examples (example_id INTEGER, user_id INTEGER, predicted_at TIMESTAMP);
INSERT INTO training_examples VALUES
  (1, 1, '2024-01-02 09:00:00'),
  (2, 2, '2024-01-02 09:00:00');

CREATE TABLE purchases (
  user_id INTEGER, amount DOUBLE, purchased_at TIMESTAMP, ingested_at TIMESTAMP
);
INSERT INTO purchases VALUES
  -- Customer 1: an old purchase, and one made Monday that arrived on Wednesday.
  (1, 10.0, '2023-12-29 15:00:00', '2023-12-29 16:00:00'),
  (1, 50.0, '2024-01-01 10:00:00', '2024-01-03 02:00:00'),
  -- Customer 2: no history at prediction time. The first purchase comes on Thursday.
  (2, 70.0, '2024-01-04 12:00:00', '2024-01-04 13:00:00');
