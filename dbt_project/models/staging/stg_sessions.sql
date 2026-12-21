select
    session_id,
    airline,
    flight_date,
    content_id,
    session_start,
    session_end,
    extract(epoch from (session_end - session_start)) / 60.0 as session_minutes,
    views,
    unique_viewers, 
    impressions,
    is_imputed
from {{ ref('raw_sessions') }}