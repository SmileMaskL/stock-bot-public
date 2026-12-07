"""US paper trading reads. Field names/TR IDs follow KIS official examples_llm.
No unsupported virtual inquire-nccs call; use inquire-ccnl with virtual filters.
"""
import math
from kis_api import KISAPIError, _us_price_str, _validate_symbol, _validate_us_exchange


def number(row, key, integer=False):
    try:
        n = float(str(row[key]).replace(',', ''))
        if not math.isfinite(n) or n < 0 or (integer and n != int(n)):
            raise ValueError()
        return int(n) if integer else n
    except (KeyError, TypeError, ValueError, OverflowError):
        raise KISAPIError('BAD_RESPONSE', 'Invalid US field: ' + key) from None


class USPaperAPI:
    def __init__(self, client):
        if client.mode != 'virtual':
            raise ValueError('US auto supports virtual only')
        self.client = client

    def history(self, start, end):
        params = {**self.client._account(), 'PDNO': '', 'ORD_STRT_DT': start,
                  'ORD_END_DT': end, 'SLL_BUY_DVSN': '00', 'CCLD_NCCS_DVSN': '00',
                  'OVRS_EXCG_CD': '', 'SORT_SQN': 'DS', 'ORD_DT': '',
                  'ORD_GNO_BRNO': '', 'ODNO': ''}
        rows, fk, nk, cont = [], '', '', ''
        for _ in range(20):
            data, headers = self.client.request('GET', '/uapi/overseas-stock/v1/trading/inquire-ccnl',
                'VTTS3035R', params={**params, 'CTX_AREA_FK200': fk, 'CTX_AREA_NK200': nk}, tr_cont=cont)
            page = data.get('output')
            if not isinstance(page, list) or any(not isinstance(r, dict) for r in page):
                raise KISAPIError('BAD_RESPONSE', 'Missing US history list')
            rows.extend(page)
            if str(headers.get('tr_cont', '')).upper() not in ('F', 'M'):
                return rows
            fk, nk, cont = data.get('ctx_area_fk200', ''), data.get('ctx_area_nk200', ''), 'N'
            if not fk and not nk:
                raise KISAPIError('BAD_RESPONSE', 'Missing pagination cursor')
        raise KISAPIError('BAD_RESPONSE', 'Incomplete US order history')

    def buying_power(self, symbol, exchange, price):
        data, _ = self.client.request('GET', '/uapi/overseas-stock/v1/trading/inquire-psamount',
            'VTTS3007R', params={**self.client._account(), 'OVRS_EXCG_CD': _validate_us_exchange(exchange),
            'OVRS_ORD_UNPR': _us_price_str(price), 'ITEM_CD': _validate_symbol(symbol)})
        row = data.get('output')
        if not isinstance(row, dict) or str(row.get('tr_crcy_cd', '')).strip() != 'USD':
            raise KISAPIError('BAD_RESPONSE', 'Missing USD buying power')
        # Do not assume auto FX / margin buying power is cash.
        return number(row, 'ord_psbl_frcr_amt'), number(row, 'max_ord_psbl_qty', True)

    def holdings(self, exchanges):
        result = {}
        for exchange in sorted(set(exchanges)):
            rows = self.client._us_paged('/uapi/overseas-stock/v1/trading/inquire-balance',
                'us_balance', {'OVRS_EXCG_CD': exchange, 'TR_CRCY_CD': 'USD'}, 'output1')
            for row in rows:
                qty = number(row, 'ovrs_cblc_qty', True)
                if not qty:
                    continue
                symbol = _validate_symbol(row.get('ovrs_pdno'))
                key = (exchange, symbol)
                if key in result:
                    raise KISAPIError('BAD_RESPONSE', 'Duplicate US holding')
                result[key] = {'qty': qty, 'sellable': number(row, 'ord_psbl_qty', True)}
        return result

    def quote(self, symbol, exchange):
        q = self.client.get_us_price(symbol, exchange)
        if not math.isfinite(q['price']) or not math.isfinite(q['prev_close']) or q['price'] <= 0 or q['prev_close'] <= 0:
            raise KISAPIError('BAD_RESPONSE', 'Invalid US quote')
        return q

    def order(self, symbol, side, qty, price, exchange, guard):
        return self.client.place_us_order(symbol, side, qty, price, exchange, guard=guard)

    def cancel(self, symbol, odno, qty, exchange, guard):
        return self.client.cancel_us_order(symbol, odno, qty, exchange, guard=guard)
