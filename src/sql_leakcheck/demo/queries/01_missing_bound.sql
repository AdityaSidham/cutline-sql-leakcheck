-- LEAKS: nothing limits the join, so every future purchase is counted.
SELECT
  e.example_id,
  coalesce(sum(p.amount), 0) AS spend
FROM training_examples AS e
LEFT JOIN purchases AS p
  ON p.user_id = e.user_id
GROUP BY e.example_id
