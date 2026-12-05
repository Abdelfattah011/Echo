from dotenv import load_dotenv
load_dotenv()
import os, psycopg2

conn = psycopg2.connect(os.environ["DATABASE_URL"])
cur = conn.cursor()
cur.execute("""
    select benchmark_run_id, mode, run_date, total_cases, broken_cases, detection_rate
    from gold.gold_scoreboard
    where bug_type = 'ALL'
    order by run_date desc
    limit 4
""")
for row in cur.fetchall():
    print(row)
conn.close()
