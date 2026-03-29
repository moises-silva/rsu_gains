rsu_gains.py — Canadian RSU Capital Gains Calculator  

Calculates capital gains/losses on RSU sales for Canadian tax purposes.  
Uses Bank of Canada daily exchange rates for USD→CAD conversion.  

MODES  
  No arguments      Auto-detect default CSV files in current directory  
  -z ZIP_FILE       Read directly from a Morgan Stanley zip export (no extraction needed)  
  -r FILE -w FILE   Specify release and withdrawal CSV files explicitly  
  
OUTPUT FILES  
  capital_gains_detail.csv   One row per vest-lot segment sold (full audit trail)  
  capital_gains_summary.csv  One row per tax year (totals)  
  lots_remaining.csv         Unsold lots at end of processing period  
