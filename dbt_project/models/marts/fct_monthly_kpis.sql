with daily as (
    select
        *,
        date_trunc('month', flight_date)::date as month_start
    from {{ ref('fct_daily_kpis') }}
)

select
    airline,
    month_start,
    extract(day from (month_start + interval '1 month' - interval '1 day'))::int as days_in_month,
    count(distinct flight_date)                                                   as days_with_data,
    sum(sessions)                                                                 as sessions,
    sum(views)                                                                    as views,
    sum(unique_viewers)                                                           as unique_viewers,
    sum(impressions)                                                              as impressions,
    round(sum(views)::numeric / nullif(sum(impressions), 0), 4)                   as engagement_rate,
    round(sum(imputed_sessions)::numeric / nullif(sum(sessions), 0), 4)           as imputed_share,
    round(sum(watch_minutes), 2)                                                  as watch_minutes
from daily
group by airline, month_start