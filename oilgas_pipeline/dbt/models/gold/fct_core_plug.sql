-- One row per NLOG core plug. Porosity and permeability units are not declared in the files; wells of all purposes.
select * from {{ ref('nlog__poroperm') }}
