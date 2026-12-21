-- views can never exceed impressions
select airline, flight_date, engagement_rate
from {{ ref('fct_daily_kpis') }}
where engagement_rate < 0 or engagement_rate > 1