-- BAD FIX: the bound is right, but in WHERE it also removes customers with no history.
SELECT
  e.example_id,
  coalesce(sum(p.amount), 0) AS spend
FROM training_examples AS e
LEFT JOIN purchases AS p
  ON p.user_id = e.user_id
WHERE p.ingested_at <= e.predicted_at
GROUP BY e.example_id
