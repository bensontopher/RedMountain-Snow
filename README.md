# Red Mountain Pass snow tracker

Daily snow, weather and avalanche information for Red Mountain Pass, Colorado (US 550 between Ouray and Silverton).

Live page: https://bensontopher.github.io/RedMountain-Snow/

- Snow, precipitation and temperature: USDA NRCS SNOTEL Red Mountain Pass (713), 11,060 ft
- Second snow and precipitation site, snow surface temperature: Swamp Angel Study Plot (CSAS station CASWP), 11,050 ft, via the Colorado Avalanche Information Center (CAIC); Senator Beck (USSBK) as backup for surface temperature
- Wind: Putney (CAPTY), Eagle (CAEGE) and Kendall Mountain (CAKDL) ridge-top stations and Senator Beck (CASBK), via CAIC
- Avalanche danger and reported avalanches: CAIC

`update.py` runs every morning from `.github/workflows/update.yml` and appends the latest days to `data.json`.
Not an avalanche forecast: read the CAIC forecast at https://avalanche.state.co.us/.
