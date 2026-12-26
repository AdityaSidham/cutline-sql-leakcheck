-- LEAKS: every value is right, but the inner join has no bound. Customer 2 is in the
-- training set only because of a purchase made after the prediction.
SELECT
  e.example_id,
  coalesce(sum(p.amount) FILTER (WHERE p.ingested_at <= e.predicted_at), 0) AS spend
FROM training_examples AS e
JOIN purchases AS p
  ON p.user_id = e.user_id
GROUP BY e.example_id
