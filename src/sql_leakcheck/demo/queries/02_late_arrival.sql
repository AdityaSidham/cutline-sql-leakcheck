-- LEAKS: bounded, but on the wrong clock. Monday's purchase arrived on Wednesday,
-- so a prediction made on Tuesday could not have seen it.
WITH recent AS (
  SELECT user_id, amount, purchased_at AS bought, ingested_at AS seen
  FROM purchases
)
SELECT
  e.example_id,
  coalesce(sum(r.amount), 0) AS spend
FROM training_examples AS e
LEFT JOIN recent AS r
  ON r.user_id = e.user_id
  AND r.bought <= e.predicted_at
GROUP BY e.example_id
