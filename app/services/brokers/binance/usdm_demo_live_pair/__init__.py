"""Demo shadow of the USD-M live pilot (hk 7516).

Every terminal P4 live action is mirrored as the same-side, same-quantity IOC
order on the USD-M Futures DEMO account, tagged ``pair_of=<P4 claim key>``.
Nothing here touches the live account for placement; the P4 journal is read
only. Default off behind ``BINANCE_DEMO_LIVE_PAIR_ENABLED``.
"""
