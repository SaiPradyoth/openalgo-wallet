import { AlertTriangle, Loader2, Plus, RefreshCw, Save, Shield, Trash2, Wallet as WalletIcon } from 'lucide-react'
import { useCallback, useEffect, useState } from 'react'
import { webClient } from '@/api/client'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Skeleton } from '@/components/ui/skeleton'
import { Switch } from '@/components/ui/switch'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { Textarea } from '@/components/ui/textarea'
import { showToast } from '@/utils/toast'

interface TierRow {
  tier_name: string
  target_pct: string
  absolute_cap_inr: string
  max_per_trade_inr: string
  max_daily_loss_inr: string
}

interface LedgerEntry {
  id: number
  tier_name: string | null
  entry_type: string
  symbol: string | null
  action: string | null
  quantity: number | null
  capital_delta_inr: number
  realized_pnl_delta_inr: number
  reason: string | null
  created_at: string | null
}

interface SummaryRow {
  summary_date: string
  trade_count: number
  realized_pnl_inr: number
  summary_text: string
}

const EMPTY_TIER: TierRow = {
  tier_name: '',
  target_pct: '',
  absolute_cap_inr: '',
  max_per_trade_inr: '',
  max_daily_loss_inr: '',
}

function toTierRow(t: {
  tier_name: string
  target_pct: number
  absolute_cap_inr: number | null
  max_per_trade_inr: number | null
  max_daily_loss_inr: number | null
}): TierRow {
  return {
    tier_name: t.tier_name,
    target_pct: String(t.target_pct),
    absolute_cap_inr: t.absolute_cap_inr == null ? '' : String(t.absolute_cap_inr),
    max_per_trade_inr: t.max_per_trade_inr == null ? '' : String(t.max_per_trade_inr),
    max_daily_loss_inr: t.max_daily_loss_inr == null ? '' : String(t.max_daily_loss_inr),
  }
}

export default function Wallet() {
  const [isLoading, setIsLoading] = useState(true)
  const [isSaving, setIsSaving] = useState(false)
  const [fetchError, setFetchError] = useState(false)

  const [mode, setMode] = useState<'sandbox' | 'live'>('sandbox')
  const [killSwitchActive, setKillSwitchActive] = useState(false)
  const [availableInr, setAvailableInr] = useState(0)

  const [capital, setCapital] = useState('')
  const [maxDailyLoss, setMaxDailyLoss] = useState('')
  const [maxOpenPositions, setMaxOpenPositions] = useState('')
  const [minSecondsBetweenOrders, setMinSecondsBetweenOrders] = useState('')

  const [tiers, setTiers] = useState<TierRow[]>([])
  const [liveAck, setLiveAck] = useState('')

  const [ledger, setLedger] = useState<LedgerEntry[]>([])
  const [summaries, setSummaries] = useState<SummaryRow[]>([])

  const fetchConfig = useCallback(async () => {
    setIsLoading(true)
    setFetchError(false)
    try {
      const res = await webClient.get('/wallet/api/config')
      if (res.data.status === 'success') {
        setMode(res.data.mode)
        setKillSwitchActive(Boolean(res.data.kill_switch_active))
        setAvailableInr(res.data.available_capital_inr ?? 0)
        setCapital(String(res.data.wallet_capital_inr ?? 0))
        setMaxDailyLoss(res.data.max_daily_loss_inr == null ? '' : String(res.data.max_daily_loss_inr))
        setMaxOpenPositions(String(res.data.max_open_positions ?? 10))
        setMinSecondsBetweenOrders(String(res.data.min_seconds_between_orders ?? 5))
        setTiers((res.data.tiers || []).map(toTierRow))
      }
    } catch {
      setFetchError(true)
      showToast.error('Failed to fetch wallet configuration')
    } finally {
      setIsLoading(false)
    }
  }, [])

  const fetchLedger = useCallback(async () => {
    try {
      const res = await webClient.get('/wallet/api/ledger?limit=50')
      if (res.data.status === 'success') setLedger(res.data.entries || [])
    } catch {
      // Non-fatal: the configuration form above still works without history.
    }
  }, [])

  const fetchSummaries = useCallback(async () => {
    try {
      const res = await webClient.get('/wallet/api/summaries?limit=14')
      if (res.data.status === 'success') setSummaries(res.data.summaries || [])
    } catch {
      // Non-fatal.
    }
  }, [])

  useEffect(() => {
    fetchConfig()
    fetchLedger()
    fetchSummaries()
  }, [fetchConfig, fetchLedger, fetchSummaries])

  const tierPctTotal = tiers.reduce((sum, t) => sum + (Number.parseFloat(t.target_pct) || 0), 0)
  const tierPctOverLimit = tierPctTotal > 100

  const updateTier = (index: number, field: keyof TierRow, value: string) => {
    setTiers((prev) => prev.map((t, i) => (i === index ? { ...t, [field]: value } : t)))
  }

  const addTier = () => setTiers((prev) => [...prev, { ...EMPTY_TIER }])
  const removeTier = (index: number) => setTiers((prev) => prev.filter((_, i) => i !== index))

  const handleSaveConfig = async () => {
    if (tierPctOverLimit) {
      showToast.error('Tier percentages must total 100% or less before saving.')
      return
    }
    setIsSaving(true)
    try {
      const res = await webClient.post('/wallet/api/config', {
        wallet_capital_inr: Number(capital) || 0,
        max_daily_loss_inr: maxDailyLoss === '' ? null : Number(maxDailyLoss),
        max_open_positions: Number(maxOpenPositions) || 1,
        min_seconds_between_orders: Number(minSecondsBetweenOrders) || 5,
        tiers: tiers
          .filter((t) => t.tier_name.trim() !== '')
          .map((t) => ({
            tier_name: t.tier_name.trim().toLowerCase(),
            target_pct: Number(t.target_pct) || 0,
            absolute_cap_inr: t.absolute_cap_inr === '' ? null : Number(t.absolute_cap_inr),
            max_per_trade_inr: t.max_per_trade_inr === '' ? null : Number(t.max_per_trade_inr),
            max_daily_loss_inr: t.max_daily_loss_inr === '' ? null : Number(t.max_daily_loss_inr),
          })),
      })
      if (res.data.status === 'success') {
        showToast.success('Wallet configuration saved.')
        fetchConfig()
      } else {
        showToast.error(res.data.message || 'Failed to save')
      }
    } catch (err: unknown) {
      const message =
        (err as { response?: { data?: { message?: string } } })?.response?.data?.message ||
        'Failed to save wallet configuration'
      showToast.error(message)
    } finally {
      setIsSaving(false)
    }
  }

  const handleModeSwitch = async (nextLive: boolean) => {
    if (!nextLive) {
      try {
        await webClient.post('/wallet/api/mode', { mode: 'sandbox' })
        setMode('sandbox')
        showToast.success('Wallet switched to Sandbox.')
      } catch {
        showToast.error('Failed to switch to Sandbox.')
      }
      return
    }
    if (!liveAck.trim()) {
      showToast.error('Type the acknowledgement sentence below before switching to Live.')
      return
    }
    try {
      await webClient.post('/wallet/api/mode', { mode: 'live', ack: liveAck.trim() })
      setMode('live')
      showToast.success('Wallet switched to Live. Real orders can now be placed.')
    } catch (err: unknown) {
      const message =
        (err as { response?: { data?: { message?: string } } })?.response?.data?.message ||
        'Failed to switch to Live.'
      showToast.error(message)
    }
  }

  const handleKillSwitch = async (active: boolean) => {
    try {
      await webClient.post('/wallet/api/killswitch', { active })
      setKillSwitchActive(active)
      showToast.success(active ? 'Kill switch activated. No new entries.' : 'Kill switch cleared.')
    } catch {
      showToast.error('Failed to update the kill switch.')
    }
  }

  const description = (
    <p className="text-text-2 flex items-start gap-2 text-sm leading-5">
      <WalletIcon className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
      <span>
        This never holds or moves your money. It only sets a ceiling on how much of your own,
        already-connected broker account an automated strategy may use. Everything below is
        enforced on this server, against the broker account you already connected.
      </span>
    </p>
  )

  if (isLoading) {
    return (
      <div data-page-flush className="space-y-4 p-4">
        <Skeleton className="h-24 w-full" />
        <Skeleton className="h-64 w-full" />
      </div>
    )
  }

  return (
    <div data-page-flush className="space-y-4">
      <Card className="border-0 border-b">
        <CardHeader className="flex flex-row items-center justify-between">
          <CardTitle>Wallet</CardTitle>
          <div className="flex items-center gap-3">
            <Badge variant={mode === 'live' ? 'default' : 'secondary'}>
              {mode === 'live' ? 'LIVE' : 'SANDBOX'}
            </Badge>
            {killSwitchActive && (
              <Badge variant="destructive" className="gap-1">
                <AlertTriangle className="size-3" /> Kill switch active
              </Badge>
            )}
          </div>
        </CardHeader>
        <CardContent className="p-0">
          <div className="border-line border-b px-(--card-pad) py-3 [--tw-border-style:var(--rule-style)]">
            {description}
          </div>
          {fetchError ? (
            <div className="flex items-center gap-2 px-(--card-pad) py-(--card-pad)">
              <Button variant="danger-outline" onClick={fetchConfig}>
                <RefreshCw /> Retry
              </Button>
            </div>
          ) : (
            <div className="grid gap-4 px-(--card-pad) py-(--card-pad) md:grid-cols-2 xl:grid-cols-4">
              <div className="space-y-1">
                <Label htmlFor="wallet-capital">Wallet capital (Rs)</Label>
                <Input
                  id="wallet-capital"
                  inputMode="decimal"
                  value={capital}
                  onChange={(e) => setCapital(e.target.value)}
                />
                <p className="text-text-2 text-xs">Available right now: Rs {availableInr.toFixed(2)}</p>
              </div>
              <div className="space-y-1">
                <Label htmlFor="max-daily-loss">Max daily loss (Rs, optional)</Label>
                <Input
                  id="max-daily-loss"
                  inputMode="decimal"
                  value={maxDailyLoss}
                  onChange={(e) => setMaxDailyLoss(e.target.value)}
                  placeholder="No limit"
                />
              </div>
              <div className="space-y-1">
                <Label htmlFor="max-open-positions">Max open positions</Label>
                <Input
                  id="max-open-positions"
                  inputMode="numeric"
                  value={maxOpenPositions}
                  onChange={(e) => setMaxOpenPositions(e.target.value)}
                />
              </div>
              <div className="space-y-1">
                <Label htmlFor="min-seconds">Seconds between orders</Label>
                <Input
                  id="min-seconds"
                  inputMode="decimal"
                  value={minSecondsBetweenOrders}
                  onChange={(e) => setMinSecondsBetweenOrders(e.target.value)}
                />
                <p className="text-text-2 text-xs">
                  Kept well under SEBI&apos;s 10 orders/second retail-algo threshold on purpose.
                </p>
              </div>
            </div>
          )}
        </CardContent>
      </Card>

      <Card className="border-0 border-b">
        <CardHeader className="flex flex-row items-center justify-between">
          <CardTitle>Risk tiers</CardTitle>
          <span className={tierPctOverLimit ? 'text-sm font-medium text-red-500' : 'text-text-2 text-sm'}>
            Total: {tierPctTotal.toFixed(1)}% {tierPctOverLimit ? '(over 100%)' : ''}
          </span>
        </CardHeader>
        <CardContent className="space-y-3 p-(--card-pad)">
          <p className="text-text-2 text-sm">
            Each tier&apos;s cap is a percentage of the wallet&apos;s current balance, recalculated on
            every order - a loss shrinks every tier automatically, a gain grows them, and your
            chosen split never changes. Set an absolute cap only if you want a tier pinned at a
            fixed rupee ceiling regardless of growth.
          </p>
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Tier name</TableHead>
                  <TableHead>% of wallet</TableHead>
                  <TableHead>Absolute cap (Rs)</TableHead>
                  <TableHead>Max per trade (Rs)</TableHead>
                  <TableHead>Max daily loss (Rs)</TableHead>
                  <TableHead />
                </TableRow>
              </TableHeader>
              <TableBody>
                {tiers.map((t, i) => (
                  <TableRow key={i}>
                    <TableCell>
                      <Input
                        value={t.tier_name}
                        placeholder="e.g. safe"
                        onChange={(e) => updateTier(i, 'tier_name', e.target.value)}
                      />
                    </TableCell>
                    <TableCell>
                      <Input
                        inputMode="decimal"
                        value={t.target_pct}
                        onChange={(e) => updateTier(i, 'target_pct', e.target.value)}
                      />
                    </TableCell>
                    <TableCell>
                      <Input
                        inputMode="decimal"
                        value={t.absolute_cap_inr}
                        placeholder="No ceiling"
                        onChange={(e) => updateTier(i, 'absolute_cap_inr', e.target.value)}
                      />
                    </TableCell>
                    <TableCell>
                      <Input
                        inputMode="decimal"
                        value={t.max_per_trade_inr}
                        placeholder="No limit"
                        onChange={(e) => updateTier(i, 'max_per_trade_inr', e.target.value)}
                      />
                    </TableCell>
                    <TableCell>
                      <Input
                        inputMode="decimal"
                        value={t.max_daily_loss_inr}
                        placeholder="No limit"
                        onChange={(e) => updateTier(i, 'max_daily_loss_inr', e.target.value)}
                      />
                    </TableCell>
                    <TableCell>
                      <Button variant="ghost" size="icon" onClick={() => removeTier(i)} aria-label="Remove tier">
                        <Trash2 className="size-4" />
                      </Button>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
          <div className="flex items-center gap-2">
            <Button variant="secondary" onClick={addTier}>
              <Plus /> Add tier
            </Button>
            <Button onClick={handleSaveConfig} disabled={isSaving || tierPctOverLimit}>
              {isSaving ? <Loader2 className="animate-spin" /> : <Save />}
              Save wallet configuration
            </Button>
          </div>
        </CardContent>
      </Card>

      <Card className="border-0 border-b">
        <CardHeader>
          <CardTitle>Safety controls</CardTitle>
        </CardHeader>
        <CardContent className="space-y-4 p-(--card-pad)">
          <div className="flex items-center justify-between gap-4">
            <div>
              <Label>Kill switch</Label>
              <p className="text-text-2 text-xs">Stops all new entries immediately. Existing positions are untouched.</p>
            </div>
            <Switch checked={killSwitchActive} onCheckedChange={handleKillSwitch} />
          </div>
          <div className="flex items-center justify-between gap-4">
            <div>
              <Label>Live mode</Label>
              <p className="text-text-2 text-xs">
                Off places no real orders. Switching this on requires the acknowledgement below.
              </p>
            </div>
            <Switch checked={mode === 'live'} onCheckedChange={handleModeSwitch} />
          </div>
          {mode !== 'live' && (
            <div className="space-y-1">
              <Label htmlFor="live-ack">
                To switch on Live, type: &quot;I understand this places real orders with my own
                money, at my own risk, and this is not SEBI-registered algo advice.&quot;
              </Label>
              <Textarea id="live-ack" value={liveAck} onChange={(e) => setLiveAck(e.target.value)} rows={2} />
            </div>
          )}
        </CardContent>
      </Card>

      <Card className="border-0">
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <Shield className="size-4" /> History
          </CardTitle>
        </CardHeader>
        <CardContent className="p-(--card-pad)">
          <Tabs defaultValue="summaries">
            <TabsList>
              <TabsTrigger value="summaries">Nightly summaries</TabsTrigger>
              <TabsTrigger value="ledger">Ledger</TabsTrigger>
            </TabsList>
            <TabsContent value="summaries" className="space-y-3 pt-3">
              {summaries.length === 0 && <p className="text-text-2 text-sm">No summaries yet.</p>}
              {summaries.map((s) => (
                <div key={s.summary_date} className="border-line rounded-md border p-3">
                  <div className="flex items-center justify-between">
                    <span className="font-medium">{s.summary_date}</span>
                    <span className={s.realized_pnl_inr >= 0 ? 'text-green-600' : 'text-red-500'}>
                      Rs {s.realized_pnl_inr.toFixed(2)} ({s.trade_count} trade(s))
                    </span>
                  </div>
                  <p className="text-text-2 mt-1 text-sm whitespace-pre-wrap">{s.summary_text}</p>
                </div>
              ))}
            </TabsContent>
            <TabsContent value="ledger" className="pt-3">
              <div className="overflow-x-auto">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>When</TableHead>
                      <TableHead>Tier</TableHead>
                      <TableHead>Type</TableHead>
                      <TableHead>Symbol</TableHead>
                      <TableHead>Action</TableHead>
                      <TableHead>Qty</TableHead>
                      <TableHead>Capital Δ</TableHead>
                      <TableHead>Reason</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {ledger.map((e) => (
                      <TableRow key={e.id}>
                        <TableCell>{e.created_at ? new Date(e.created_at).toLocaleString() : '-'}</TableCell>
                        <TableCell>{e.tier_name || '-'}</TableCell>
                        <TableCell>{e.entry_type}</TableCell>
                        <TableCell>{e.symbol || '-'}</TableCell>
                        <TableCell>{e.action || '-'}</TableCell>
                        <TableCell>{e.quantity ?? '-'}</TableCell>
                        <TableCell>{e.capital_delta_inr.toFixed(2)}</TableCell>
                        <TableCell className="max-w-xs truncate" title={e.reason || ''}>
                          {e.reason || '-'}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            </TabsContent>
          </Tabs>
        </CardContent>
      </Card>
    </div>
  )
}
