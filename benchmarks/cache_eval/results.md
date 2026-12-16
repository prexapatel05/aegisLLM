# Cache quality: semantic threshold sweep

Model `BAAI/bge-small-en-v1.5`, 60 intent groups x 4 phrasings (180 positive queries), 91 near-miss pairs, 3 candidates re-checked per lookup. Run 2026-12-21 17:22 UTC; embedding took 3.3 s.

Near-miss FP rate counts wrong-group answers too (just as wrong). Target: <= 1 %.

| variant | threshold | hit rate | wrong-group hits | near-miss FPs | FP rate |
| --- | --- | --- | --- | --- | --- |
| cosine only | 0.80 | 91.7% | 0 | 64 / 91 | 70.33% |
| cosine only | 0.83 | 83.3% | 0 | 45 / 91 | 49.45% |
| cosine only | 0.85 | 76.1% | 0 | 42 / 91 | 46.15% |
| cosine only | 0.88 | 56.7% | 0 | 33 / 91 | 36.26% |
| cosine only | 0.90 | 42.8% | 0 | 25 / 91 | 27.47% |
| cosine only | 0.93 | 23.9% | 0 | 13 / 91 | 14.29% |
| cosine only | 0.95 | 10.0% | 0 | 8 / 91 | 8.79% |
| re-check (all rules) | 0.80 | 79.4% | 1 | 10 / 91 | 12.09% |
| re-check (all rules) | 0.83 | 71.1% | 0 | 6 / 91 | 6.59% |
| re-check (all rules) | 0.85 | 64.4% | 0 | 4 / 91 | 4.40% |
| re-check (all rules) | 0.88 | 47.8% | 0 | 1 / 91 | 1.10% |
| re-check (all rules) | 0.90 | 36.1% | 0 | 0 / 91 | 0.00% |
| re-check (all rules) | 0.93 | 21.1% | 0 | 0 / 91 | 0.00% |
| re-check (all rules) | 0.95 | 9.4% | 0 | 0 / 91 | 0.00% |
| re-check without substitution | 0.80 | 91.7% | 0 | 37 / 91 | 40.66% |
| re-check without substitution | 0.83 | 83.3% | 0 | 24 / 91 | 26.37% |
| re-check without substitution | 0.85 | 76.1% | 0 | 22 / 91 | 24.18% |
| re-check without substitution | 0.88 | 56.7% | 0 | 14 / 91 | 15.38% |
| re-check without substitution | 0.90 | 42.8% | 0 | 11 / 91 | 12.09% |
| re-check without substitution | 0.93 | 23.9% | 0 | 4 / 91 | 4.40% |
| re-check without substitution | 0.95 | 10.0% | 0 | 1 / 91 | 1.10% |
| re-check without antonym list | 0.80 | 79.4% | 1 | 12 / 91 | 14.29% |
| re-check without antonym list | 0.83 | 71.1% | 0 | 7 / 91 | 7.69% |
| re-check without antonym list | 0.85 | 64.4% | 0 | 5 / 91 | 5.49% |
| re-check without antonym list | 0.88 | 47.8% | 0 | 2 / 91 | 2.20% |
| re-check without antonym list | 0.90 | 36.1% | 0 | 0 / 91 | 0.00% |
| re-check without antonym list | 0.93 | 21.1% | 0 | 0 / 91 | 0.00% |
| re-check without antonym list | 0.95 | 9.4% | 0 | 0 / 91 | 0.00% |

## Best threshold per variant (highest hit rate with FP <= 1 %)

- **cosine only**: no threshold met FP <= 1 %
- **re-check (all rules)**: 0.90 -> 36.1% hit rate
- **re-check without substitution**: no threshold met FP <= 1 %
- **re-check without antonym list**: 0.90 -> 36.1% hit rate

## Closest near-miss pairs

| similarity | cached | asked | re-check |
| --- | --- | --- | --- |
| 0.999 | How do I copy a file from local to remote over SSH? | How do I copy a file from remote to local over SSH? | reversal |
| 0.997 | How do I migrate a database from MySQL to PostgreSQL? | How do I migrate a database from PostgreSQL to MySQL? | reversal |
| 0.997 | How do I convert Celsius to Fahrenheit? | How do I convert Fahrenheit to Celsius? | reversal |
| 0.996 | How do I convert km/h to m/s? | How do I convert m/s to km/h? | reversal |
| 0.994 | How do I convert UTC to IST? | How do I convert IST to UTC? | reversal |
| 0.990 | How do I convert SQL rows to JSON? | How do I convert JSON to SQL rows? | reversal |
| 0.989 | Python: how to convert a string to an integer? | Python: how to convert an integer to a string? | reversal |
| 0.961 | How do I serialize JSON in Java? | How do I serialize JSON in Python? | substitution |
| 0.947 | How long should I boil an egg for a hard-boiled egg? | How long should I boil an egg for a soft-boiled egg? | antonym |
| 0.942 | How do I undo the last git commit? | How do I undo the last git push? | substitution |
| 0.938 | How do I pause a billing cycle? | How do I resume a billing cycle? | substitution |
| 0.937 | How do I block a sender in email? | How do I unblock a sender in email? | substitution |

## Paraphrases the re-check rejected at 0.90 (12; safe misses)

| similarity | asked | cached phrasing | rule |
| --- | --- | --- | --- |
| 0.952 | When was the end of World War Two? | When did World War II end? | substitution |
| 0.945 | How can I see which Docker containers are running? | How do I list running Docker containers? | substitution |
| 0.941 | What are the steps to end my subscription? | How do I cancel my subscription? | substitution |
| 0.936 | Explain async versus multithreading in Python. | What is the difference between async and threads in Python? | substitution |
| 0.935 | Where is the dark mode setting? | How do I enable dark mode? | substitution |
| 0.925 | If it's 3 PM in India, what time is it in New York? | What time is 3 PM IST in New York? | substitution |
| 0.925 | What is compound interest and how is it calculated? | How does compound interest work? | substitution |
| 0.917 | How can I get my account deleted? | How do I delete my account? | substitution |
| 0.913 | What's the formula from Celsius to Fahrenheit? | How do I convert Celsius to Fahrenheit? | substitution |
| 0.908 | Name the world's tallest mountain. | What is the tallest mountain in the world? | substitution |
| 0.906 | Where do I find my invoice? | Where can I download my invoice? | substitution |
| 0.903 | How do I get a copy of my invoice? | Where can I download my invoice? | substitution |
