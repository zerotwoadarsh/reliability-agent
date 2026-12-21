-- A session cannot end before it starts
select session_id, session_start, session_end
from {{ ref('stg_sessions') }}
where session_end <= session_start