"""Read-only Solana and EVM public-RPC balance polling."""
from __future__ import annotations
import json,os
from urllib.request import Request,urlopen

class RPCError(RuntimeError): pass
SOLANA_DEFAULT="https://api.mainnet-beta.solana.com"
SOL_USDC_MINT="EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SOL_USDG_MINT="2u1tszSeqZ3qBWF3uNGPFc8TzMk2tdiwknnRMWGWjGWH"
EVM_CHAINS={
 "ethereum":{"url":"https://ethereum-rpc.publicnode.com","tokens":{"USDC":"0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48","USDT":"0xdAC17F958D2ee523a2206206994597C13D831ec7"}},
 "base":{"url":"https://base-rpc.publicnode.com","tokens":{"USDC":"0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"}},
 "arbitrum":{"url":"https://arbitrum-one-rpc.publicnode.com","tokens":{"USDC":"0xaf88d065e77c8cC2239327C5EDb3A432268e5831","USDT":"0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9"}},
 "polygon":{"url":"https://polygon-bor-rpc.publicnode.com","tokens":{"USDC":"0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359","USDT":"0xc2132D05D31c914a87C6611C10748AEb04B58e8F"}},
 "optimism":{"url":"https://optimism-rpc.publicnode.com","tokens":{"USDC":"0x0b2C639c533813f4Aa9D7837CAf62653d097Ff85"}},
}
def _rpc_call(url,method,params):
    data=json.dumps({"jsonrpc":"2.0","id":1,"method":method,"params":params}).encode()
    req=Request(url,data=data,headers={"Content-Type":"application/json","User-Agent":"lx-bounty-loop/1.0"})
    try:
        with urlopen(req,timeout=15) as r: result=json.loads(r.read().decode())
    except Exception as exc: raise RPCError(str(exc)) from exc
    if result.get("error"):raise RPCError(str(result["error"]))
    return result.get("result")

class Treasury:
    def __init__(self,db,rpc_call=None): self.db=db; self.rpc_call=rpc_call or _rpc_call
    def _call(self,url,method,params): return self.rpc_call(url,method,params)
    def _solana(self,address,now):
        url=os.environ.get("LX_BOUNTY_SOLANA_RPC",SOLANA_DEFAULT)
        checks=[("SOL",lambda:self._call(url,"getBalance",[address])["value"]/1e9)]
        for asset,mint in (("USDC",SOL_USDC_MINT),("USDG",SOL_USDG_MINT)):
            def token_balance(mint=mint):
                result=self._call(url,"getTokenAccountsByOwner",[address,{"mint":mint},{"encoding":"jsonParsed"}])
                return sum(float(((v.get("account",{}).get("data",{}).get("parsed",{}).get("info",{}).get("tokenAmount",{}).get("uiAmount")) or 0)) for v in result.get("value",[]))
            checks.append((asset,token_balance))
        for asset,fn in checks:self._capture("solana",address,asset,fn,now,0.001 if asset=="SOL" else 0.01)
    def _evm(self,chain,address,now):
        conf=EVM_CHAINS[chain]; url=os.environ.get("LX_BOUNTY_%s_RPC"%chain.upper(),conf["url"])
        self._capture(chain,address,{"ethereum":"ETH","base":"ETH","arbitrum":"ETH","polygon":"POL","optimism":"ETH"}[chain],lambda:int(self._call(url,"eth_getBalance",[address,"latest"]),16)/1e18,now,0.001)
        addr=address.lower().removeprefix("0x")
        if len(addr)!=40 or any(c not in "0123456789abcdef" for c in addr): raise RPCError("invalid public EVM address")
        data="0x70a08231"+addr.rjust(64,"0")
        for asset,contract in conf["tokens"].items():
            self._capture(chain,address,asset,lambda contract=contract:int(self._call(url,"eth_call",[{"to":contract,"data":data},"latest"]),16)/1e6,now,0.01)
    def _capture(self,chain,address,asset,fn,now,threshold):
        try:
            balance=float(fn())
            if balance<0:raise RPCError("negative balance")
        except Exception as exc:
            self.db.record_snapshot(chain,address,asset,0.0,"error",str(exc),checked_at=now)
            return
        previous=self.db.get_latest_ok_balance(chain,address,asset)
        self.db.record_snapshot(chain,address,asset,balance,"ok","",checked_at=now)
        if previous:
            delta=balance-float(previous["balance"])
            if delta>=threshold:
                event_id=self.db.add_payout_event(chain,address,asset,previous["balance"],balance,delta,detected_at=now)
                self._alerts.append({"id":event_id,"chain":chain,"address":address,"asset":asset,"prev_balance":previous["balance"],"new_balance":balance,"delta":delta})
    def check_balances(self,now_ts=None):
        import time
        now=int(time.time() if now_ts is None else now_ts); self._alerts=[]
        sol_raw=os.environ.get("LX_BOUNTY_SOLANA_ADDRESS","").strip()
        seen_sol=set()
        for sol in (a.strip() for a in sol_raw.split(",") if a.strip()):
            if sol not in seen_sol:
                seen_sol.add(sol)
                self._solana(sol,now)
        shared_evm=os.environ.get("LX_BOUNTY_EVM_ADDRESS","").strip()
        for chain in EVM_CHAINS:
            address=(os.environ.get("LX_BOUNTY_%s_ADDRESS"%chain.upper(),"").strip() or shared_evm)
            if address:
                try:self._evm(chain,address,now)
                except Exception as exc:
                    # Bad address or setup: record error snapshots for that chain's assets.
                    assets=[{"ethereum":"ETH","base":"ETH","arbitrum":"ETH","polygon":"POL","optimism":"ETH"}[chain],*EVM_CHAINS[chain]["tokens"]]
                    for asset in assets:self.db.record_snapshot(chain,address,asset,0,"error",str(exc),checked_at=now)
        return list(self._alerts)
