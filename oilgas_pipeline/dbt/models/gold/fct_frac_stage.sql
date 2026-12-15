-- One row per fracturing stage in the HFTS-2 OptaSense fracture maps: timing and perforation geometry only, no
-- pressure, rate or proppant history. Depth units are not declared.
select *, cast(stage_start_utc as date) as stage_date from {{ ref('hfts2__fracture_map') }}
