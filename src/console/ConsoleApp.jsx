import React, {useCallback, useEffect, useRef, useState} from 'react'
import {Bell, BookOpenText, Boxes, ClipboardList, FileText, Gauge, KeyRound, LogOut, MessageSquareText, Plug, Rocket, Settings, Siren, Users, X} from 'lucide-react'
import {call, SEVERITY, when} from './api.js'
import {fillExampleOnTab} from './exampleFill.js'
import {AlertsPage, ClustersPage, DeployPage, KnowledgePage, LoadTestPage, OverviewPage, PlaygroundPage, ReportPage, SettingsPage} from './ConsolePages.jsx'
import {ApiKeysPage, IntegrationsPage, InvitePage, TeamPage} from './ConsoleTeam.jsx'
import '../routing-analysis.css'
import './console.css'

export const TABS = [
  ['overview', '시작하기', Gauge], ['clusters', '클러스터·서버', Boxes], ['deploy', '설치·배포', Rocket],
  ['loadtest', '분배 테스트', ClipboardList], ['playground', 'AI 요청', MessageSquareText], ['alerts', '알림', Siren],
  ['knowledge', '지식베이스 RAG', BookOpenText], ['report', '운영 보고서', FileText], ['team', '팀원', Users],
  ['integrations', '연동·알림 채널', Plug], ['apikeys', 'API 키', KeyRound], ['settings', '회사·보고서 정보', Settings],
]
const inviteToken = () => (window.location.hash.match(/^#console\/invite\/([A-Za-z0-9_-]{20,100})$/) || [])[1]
const tabFromHash = () => {
  const id = window.location.hash.replace(/^#console\/?/, '')
  return TABS.some(([key]) => key === id) ? id : 'overview'
}
export const go = tab => { window.location.hash = `#console/${tab}` }

function AuthScreen({onDone}) {
  const [mode, setMode] = useState('signup')
  const [form, setForm] = useState({company: '', name: '', title: '', email: '', password: ''})
  const [error, setError] = useState(''), [busy, setBusy] = useState(false), [config, setConfig] = useState({signup: 'open'})
  const captcha = useRef(null), widget = useRef(null)
  const set = key => event => setForm(previous => ({...previous, [key]: event.target.value}))
  useEffect(() => { call('/auth/config').then(value => { setConfig(value); if (value.signup !== 'open' && !value.owner_setup) setMode('login') }).catch(() => {}) }, [])
  useEffect(() => {
    if (!config.turnstile_site_key || mode !== 'signup') return
    const render = () => { if (window.turnstile && captcha.current && !widget.current) widget.current = window.turnstile.render(captcha.current, {sitekey: config.turnstile_site_key}) }
    if (window.turnstile) render()
    else if (!document.getElementById('cf-turnstile')) {
      const script = Object.assign(document.createElement('script'), {id: 'cf-turnstile', src: 'https://challenges.cloudflare.com/turnstile/v0/api.js', async: true, onload: render})
      document.head.append(script)
    }
    return () => { if (widget.current && window.turnstile) { window.turnstile.remove(widget.current); widget.current = null } }
  }, [config.turnstile_site_key, mode])
  async function submit(event) {
    event.preventDefault()
    setBusy(true); setError('')
    try {
      const token = widget.current && window.turnstile ? window.turnstile.getResponse(widget.current) : ''
      await call(mode === 'signup' ? '/auth/signup' : '/auth/login', {body: mode === 'signup' ? {...form, captcha: token || ''} : {email: form.email, password: form.password}})
      onDone()
    } catch (e) { setError(e.message) } finally { setBusy(false) }
  }
  const field = (key, label, props = {}) => <label>{label}<input value={form[key]} onChange={set(key)} required {...props}/></label>
  return <section className="routing-analysis-card console-auth" aria-labelledby="console-auth-title">
    <div className="console-auth-intro">
      <span className="routing-analysis-kicker">QLess · AI 추론 서버 로드밸런싱 솔루션</span>
      <h2 id="console-auth-title">GPU 서버를 등록하면<br/>설치부터 분배까지 한 번에</h2>
      <ul>
        <li>로드밸런서와 GPU 서버를 등록하고 언제든 추가·삭제</li>
        <li>모델(Qwen 등)·게이트웨이 설치 과정과 분배 테스트 자동 실행</li>
        <li>장애 감지 시 페이지 알림, 기간별 운영 보고서</li>
        <li>운영 문서와 기록으로 답하는 RAG 운영 도우미</li>
      </ul>
    </div>
    <form className="console-form console-auth-form" onSubmit={submit}>
      <div className="console-segment" role="tablist" aria-label="로그인 또는 가입">
        {[['signup', config.owner_setup ? '관리자 계정 만들기' : '무료로 시작하기'], ['login', '로그인']].filter(([key]) => key === 'login' || config.signup === 'open' || config.owner_setup).map(([key, label]) =>
          <button key={key} type="button" role="tab" aria-selected={mode === key} onClick={() => {setMode(key); setError('')}}>{label}</button>)}
      </div>
      {mode === 'signup' && <>
        {field('company', '회사명', {autoComplete: 'organization', maxLength: 80, placeholder: '예: 에이아이캡 주식회사'})}
        <div className="console-row">{field('name', '이름', {autoComplete: 'name', maxLength: 40})}{field('title', '직책', {maxLength: 40, placeholder: '예: 인프라팀 매니저', required: false})}</div>
      </>}
      {field('email', '업무용 이메일', {type: 'email', autoComplete: 'email', maxLength: 120})}
      {field('password', '비밀번호', {type: 'password', minLength: 8, maxLength: 128, autoComplete: mode === 'signup' ? 'new-password' : 'current-password', placeholder: mode === 'signup' ? '8자 이상' : undefined})}
      {mode === 'signup' && <label className="console-honeypot" aria-hidden="true">웹사이트<input tabIndex={-1} autoComplete="off" value={form.website || ''} onChange={set('website')}/></label>}
      {mode === 'signup' && config.turnstile_site_key && <div ref={captcha}/>}
      {config.owner_setup && mode === 'signup' && <p className="console-muted">첫 관리자 계정을 만듭니다. 서버에 지정된 이메일로만 가입할 수 있습니다.</p>}
      {config.signup !== 'open' && !(config.owner_setup && mode === 'signup') && <p className="console-muted">{config.signup === 'invite' ? '새 가입은 초대 링크로만 받습니다.' : '지금은 새 가입을 받지 않습니다.'}</p>}
      {error && <p className="console-error" role="alert">{error}</p>}
      <button className="console-primary" disabled={busy}>{busy ? '처리 중…' : mode === 'signup' ? '가입하고 콘솔 열기' : '로그인'}</button>
    </form>
  </section>
}

function WorkspacePicker({current, onSwitched}) {
  const [items, setItems] = useState([])
  useEffect(() => { call('/workspaces').then(setItems).catch(() => {}) }, [])
  return <label className="console-cluster-pick">회사
    <select value={current} onChange={async event => { await call('/workspaces/switch', {body: {workspace_id: Number(event.target.value)}}); onSwitched() }}>
      {items.map(w => <option key={w.id} value={w.id}>{w.name}</option>)}
    </select></label>
}

function Toasts({items, close}) {
  return <div className="console-toasts" aria-live="assertive">
    {items.map(item => <div key={item.id} className={`console-toast ${SEVERITY[item.severity]?.[1]}`} role={item.severity === 'critical' ? 'alert' : 'status'}>
      <div><strong>{SEVERITY[item.severity]?.[0]} · {item.title}</strong><p>{item.message}</p></div>
      <button type="button" aria-label="알림 닫기" onClick={() => close(item.id)}><X size={16}/></button>
    </div>)}
  </div>
}

export default function ConsoleApp() {
  const [me, setMe] = useState(null), [state, setState] = useState('loading'), [error, setError] = useState('')
  const [tab, setTab] = useState(tabFromHash)
  const [clusters, setClusters] = useState([]), [clusterId, setClusterId] = useState(null)
  const [unread, setUnread] = useState(0), [recent, setRecent] = useState([]), [bell, setBell] = useState(false), [toasts, setToasts] = useState([])
  const latest = useRef(null)

  const refresh = useCallback(async () => {
    try {
      const [profile, list] = await Promise.all([call('/me'), call('/clusters')])
      setMe(profile); setClusters(list); setUnread(profile.unread); setState('ready')
      setClusterId(previous => list.some(c => c.id === previous) ? previous : list[0]?.id ?? null)
    } catch (e) {
      if (e.status === 401) setState('auth')
      else { setError(e.message); setState('error') }
    }
  }, [])
  useEffect(() => { refresh() }, [refresh])
  useEffect(() => {
    document.addEventListener('keydown', fillExampleOnTab)
    return () => document.removeEventListener('keydown', fillExampleOnTab)
  }, [])
  useEffect(() => {
    const update = () => setTab(tabFromHash())
    window.addEventListener('hashchange', update)
    return () => window.removeEventListener('hashchange', update)
  }, [])
  useEffect(() => {
    if (state !== 'ready') return
    let alive = true, timer
    async function poll() {
      try {
        const data = await call(`/notifications?after=${latest.current ?? 0}`)
        if (!alive) return
        if (latest.current != null && data.alerts.length) {
          const fresh = data.alerts.filter(a => a.id > latest.current).slice(0, 3)
          setToasts(previous => [...fresh, ...previous].slice(0, 4))
          for (const item of fresh) if (item.severity !== 'critical') setTimeout(() => setToasts(p => p.filter(t => t.id !== item.id)), 7000)
          if (fresh.some(a => a.kind !== 'job')) refresh()
        }
        latest.current = data.latest
        setUnread(data.unread)
        if (latest.current === data.latest && data.alerts.length) setRecent(previous => [...data.alerts, ...previous.filter(p => !data.alerts.some(a => a.id === p.id))].slice(0, 8))
      } catch (e) { if (e.status === 401) setState('auth') }
      if (alive) timer = setTimeout(poll, 4000)
    }
    poll()
    return () => { alive = false; clearTimeout(timer) }
  }, [state, refresh])

  async function logout() {
    try { await call('/auth/logout', {method: 'POST'}) } catch { /* session already gone */ }
    setMe(null); setClusters([]); latest.current = null; setRecent([]); setState('auth')
  }

  const token = inviteToken()
  if (token && state !== 'loading') return <div className="routing-analysis console"><InvitePage token={token} signedIn={state === 'ready'} onDone={() => {setState('loading'); refresh()}}/></div>
  if (state === 'loading') return <div className="routing-analysis console"><p className="console-muted">콘솔을 불러오는 중입니다…</p></div>
  if (state === 'error') return <div className="routing-analysis console"><section className="routing-analysis-card"><h3>콘솔에 연결할 수 없습니다</h3><p>{error}</p><button className="console-primary" onClick={() => {setState('loading'); refresh()}}>다시 시도</button></section></div>
  if (state === 'auth') return <div className="routing-analysis console"><AuthScreen onDone={() => {setState('loading'); refresh()}}/></div>

  const cluster = clusters.find(c => c.id === clusterId) || null
  const shared = {me, clusters, cluster, clusterId, setClusterId, refresh}
  const Page = {overview: OverviewPage, clusters: ClustersPage, deploy: DeployPage, loadtest: LoadTestPage, playground: PlaygroundPage,
    alerts: AlertsPage, knowledge: KnowledgePage, report: ReportPage, settings: SettingsPage, team: TeamPage,
    integrations: IntegrationsPage, apikeys: ApiKeysPage}[tab]
  return <div className="routing-analysis console">
    <section className="routing-analysis-intro console-top">
      <div>
        <span className="routing-analysis-kicker">{me.user.workspace} · {me.user.plan === 'trial' ? '체험판' : me.user.plan}</span>
        <h2>QLess 솔루션 콘솔</h2>
        <small>{me.user.name}{me.user.title ? ` · ${me.user.title}` : ''} · {me.user.email} · 권한 {me.user.role_label}</small>
      </div>
      <div className="console-top-actions">
        {me.workspaces > 1 && <WorkspacePicker current={me.user.workspace_id} onSwitched={() => {setState('loading'); refresh()}}/>}
        {clusters.length > 0 && <label className="console-cluster-pick">클러스터
          <select value={clusterId ?? ''} onChange={event => setClusterId(Number(event.target.value))}>
            {clusters.map(c => <option key={c.id} value={c.id}>{c.name}</option>)}
          </select></label>}
        <div className="console-bell">
          <button type="button" aria-label={`알림 ${unread}건 읽지 않음`} aria-expanded={bell} onClick={() => setBell(x => !x)}><Bell size={19}/>{unread > 0 && <b>{unread > 99 ? '99+' : unread}</b>}</button>
          {bell && <div className="console-bell-menu" role="dialog" aria-label="최근 알림">
            <div className="console-bell-head"><strong>최근 알림</strong><button type="button" onClick={async () => {await call('/alerts-read-all', {method: 'POST'}); setUnread(0)}}>모두 읽음</button></div>
            {recent.length ? recent.map(a => <button type="button" key={a.id} className={`console-bell-item ${a.read ? '' : 'unread'}`} onClick={() => {setBell(false); go('alerts')}}>
              <span className={`console-chip ${SEVERITY[a.severity]?.[1]}`}>{SEVERITY[a.severity]?.[0]}</span><span><strong>{a.title}</strong><small>{when(a.created_at)} · {a.cluster_name || '전체'}</small></span>
            </button>) : <p className="console-muted">아직 알림이 없습니다.</p>}
            <button type="button" className="console-link" onClick={() => {setBell(false); go('alerts')}}>알림 전체 보기</button>
          </div>}
        </div>
        <button type="button" className="console-ghost" onClick={logout}><LogOut size={16}/>로그아웃</button>
      </div>
    </section>
    <nav className="console-tabs" aria-label="콘솔 메뉴">
      {TABS.map(([key, label, Icon]) => <a key={key} href={`#console/${key}`} aria-current={tab === key ? 'page' : undefined}><Icon size={16}/>{label}
        {key === 'alerts' && unread > 0 && <b>{unread}</b>}</a>)}
    </nav>
    <Page {...shared}/>
    <Toasts items={toasts} close={id => setToasts(previous => previous.filter(t => t.id !== id))}/>
  </div>
}
