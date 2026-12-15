-- One row per depth sample of HFTS-2 derived rock properties (third-party analysis, not direct measurement).
select * from {{ ref('hfts2__rock_property') }}
