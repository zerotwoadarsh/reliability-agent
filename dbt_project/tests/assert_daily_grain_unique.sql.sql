-- fct_daily_kpis must have exactly one row per airline per day
select airline, flight_date, count(*) as n
from {{ ref('fct_daily_kpis') }}
group by 1, 2
having count(*) > 1