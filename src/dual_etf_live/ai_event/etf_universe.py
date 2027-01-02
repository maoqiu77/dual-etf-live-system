"""Research candidates: market data and issuer review are required before use."""
import re

from .models import LeveragedEtfSpec

_REGISTRY = {
    'ANT': ('ANT', 'ANTC:2 ANTQ:-2', 'anthropic', ''),
    'NVDA': ('NVDA', 'NVDL:2 NVDX:2 NVD:-2 NVDD:-1 NVDQ:-2', 'nvidia|blackwell gpu', '1045810'),
    'TSLA': ('TSLA', 'TSLL:2 TSLT:2 TSLZ:-2 TSDD:-2 TSLS:-1', 'tesla', '1318605'),
    'AAPL': ('AAPL', 'AAPU:2 AAPD:-1', 'apple inc|iphone|ipad', '320193'),
    'MSFT': ('MSFT', 'MSFU:2 MSFD:-1', 'microsoft|microsoft azure|github', '789019'),
    'AMZN': ('AMZN', 'AMZU:2 AMZD:-1', 'amazon|amazon web services|(?-i:AWS)', '1018724'),
    'GOOGL': ('GOOGL', 'GGLL:2 GGLS:-1', 'alphabet inc|google|GOOG|youtube|waymo', '1652044'),
    'META': ('META', 'METU:2 METD:-1', 'meta platforms|instagram|whatsapp', '1326801'),
    'AMD': ('AMD', 'AMDL:2 AMDD:-1', 'advanced micro devices', '2488'),
    'COIN': ('COIN', 'CONL:2 CONI:-2', 'coinbase', '1679788'),
    'MSTR': ('MSTR', 'MSTU:2 MSTX:2 MSTZ:-2 SMST:-2', 'microstrategy|strategy inc', '1050446'),
    'PLTR': ('PLTR', 'PLTU:2 PLTD:-1', 'palantir', '1321655'),
    'AVGO': ('AVGO', 'AVL:2 AVS:-2', 'broadcom|vmware', '1730168'),
    'NFLX': ('NFLX', 'NFXL:2 NFXS:-2', 'netflix', '1065280'),
    'SP500': ('SPY', 'SSO:2 UPRO:3 SDS:-2 SPXU:-3', 's&p 500|s&p500|fomc|nonfarm payrolls|consumer price index|cpi|pce', ''),
    'NASDAQ100': ('QQQ', 'QLD:2 TQQQ:3 QID:-2 SQQQ:-3', 'nasdaq.?100', ''),
    'SEMICONDUCTORS': ('SOXX', 'SOXL:3 USD:2 SOXS:-3', 'semiconductors?|chip exports?', ''),
    'FINANCIALS': ('XLF', 'FAS:3 FAZ:-3', 'banking sector|financial sector', ''),
    'ENERGY': ('XLE', 'ERX:2 ERY:-2', 'energy sector', ''),
    'CRUDE_OIL': ('USO', 'UCO:2 SCO:-2', 'crude oil|opec', ''),
    'BIOTECH': ('XBI', 'LABU:3 LABD:-3', 'biotech', ''),
    'SMALL_CAP': ('IWM', 'TNA:3 TZA:-3', 'russell 2000|small.caps?', ''),
    'LONG_TREASURY': ('TLT', 'TMF:3 TMV:-3', 'treasury yields?|treasury bonds?', ''),
    'MU': ('MU', 'MUU:2 MULL:2 MUZ:-2 MUD:-1', 'micron technology|micron', '723125'),
    'SMCI': ('SMCI', 'SMCX:2 SMCL:2 SMCZ:-2', 'super micro computer|supermicro', '1375365'),
    'BITCOIN': ('IBIT', 'BITX:2 SBIT:-2', 'bitcoin futures|spot bitcoin|bitcoin prices?', ''),
    'SILVER': ('SLV', 'AGQ:2 ZSL:-2', 'silver futures|silver prices?', ''),
    'DOW30': ('DIA', 'UDOW:3 SDOW:-3', 'dow jones industrial average|dow 30', ''),
    'GOLD': ('GLD', 'UGL:2 GLL:-2', 'gold futures|gold prices', ''),
}
CIK_TO_TICKER = {cik: name for name, (_, _, _, cik) in _REGISTRY.items() if cik}
CATALOG = {name: tuple(LeveragedEtfSpec(name, ref, spec.split(':')[0], int(spec.split(':')[1]))
                       for spec in specs.split()) for name, (ref, specs, _, _) in _REGISTRY.items()}
_INSTRUMENTS = frozenset(spec.ticker for group in CATALOG.values() for spec in group)
_FORBIDDEN = frozenset('SPY QQQ GLD TLT SHY SGOV SPYM QQQM GLDM'.split())


REFERENCE_TO_CANONICAL = {group[0].reference:name for name,group in CATALOG.items()}


SYMBOL_ALIASES = REFERENCE_TO_CANONICAL | {'GOOG':'GOOGL','SPX':'SP500','NDX':'NASDAQ100','DJIA':'DOW30','WTI':'CRUDE_OIL'}

def normalize_underlying(symbol):
    return SYMBOL_ALIASES.get(symbol,symbol)


def extract_underlyings_from_text(text, *, legacy=False):
    originals = {'AAPL':'apple inc','MSFT':'microsoft','AMZN':'amazon','GOOGL':'alphabet|google|GOOG',
                 'META':'meta platforms','MSTR':'microstrategy','AVGO':'broadcom','NVDA':'nvidia'}
    new_groups = {'MU','SMCI','BITCOIN','SILVER','DOW30'}
    return tuple(name for name, (_, _, aliases, _) in _REGISTRY.items()
                 if not (legacy and name in new_groups) and (
                     re.search(rf'(?<!\w)(?:{originals.get(name,aliases) if legacy else aliases})(?!\w)', text, re.I)
                     or re.search(rf'(?<!\w){name}(?!\w)' if name!='MU' else r'(?:\$|NASDAQ:\s*)MU\b', text)))


def get_forbidden_dual_etf_tickers(app_cfg=None):
    return _FORBIDDEN.union(app_cfg.managed_execution_tickers() if app_cfg is not None else ())


def assert_not_dual_etf_ticker(symbol, forbidden=()):
    if symbol in _FORBIDDEN or symbol in forbidden or symbol not in _INSTRUMENTS:
        raise ValueError('ETF_NOT_ALLOWED')


def select_etf_candidates(underlying, direction, forbidden=()):
    if direction not in ('LONG', 'SHORT'):
        return ()
    return tuple(s for s in CATALOG.get(underlying, ()) if (s.leverage > 0) == (direction == 'LONG')
                 and s.ticker not in _FORBIDDEN and s.ticker not in forbidden)



def verify_etf_leverage_from_description(ticker, expected_leverage, description):
    """Reject explicitly conflicting broker metadata; not an entitlement check."""
    if not description:
        return
    desc=description.upper().replace('−','-')
    for sign, number in re.findall(r'(?<![A-Z0-9.])([+-]?)([1-9]\d*(?:\.\d+)?)\s*X\b',desc):
        if float(number)!=abs(expected_leverage) or sign and (sign=='-')!=(expected_leverage<0):
            raise ValueError('LEVERAGE_MISMATCH')
    if (re.search(r'\b(?:ULTRAPRO|ULTRA PRO)\b',desc) and abs(expected_leverage)!=3
            or re.search(r'\bULTRA(?:SHORT)?\b',desc) and not re.search(r'\bULTRA PRO\b',desc) and abs(expected_leverage)!=2):
        raise ValueError('LEVERAGE_MISMATCH')
    inverse=bool(re.search(r'\b(?:SHORT|INVERSE|BEAR|ULTRASHORT|ULTRAPRO SHORT)\b',desc))
    positive=bool(re.search(r'\b(?:LONG|BULL)\b',desc))
    if (inverse and expected_leverage>0) or (positive and expected_leverage<0):
        raise ValueError('LEVERAGE_MISMATCH')
