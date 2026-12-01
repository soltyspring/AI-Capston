import React, { useEffect, useState } from 'react'
import { Activity, ChevronDown, Clock3, Database, GitBranch, LayoutDashboard, Menu, Server, Terminal } from 'lucide-react'
import ActualDashboard from './ActualDashboard.jsx'
import RoutingAnalysis from './RoutingAnalysis.jsx'
import { TABS } from './console/tabs.js'

const ConsoleApp = React.lazy(() => import('./console/ConsoleApp.jsx'))

// Live dashboard of the operating QLess cluster, shown as a menu group inside the console.
const SECTIONS = [
  [LayoutDashboard, '대시보드', '#overview', 'overview'],
  [Activity, '실시간 요청 흐름', '#live-flow', 'actual-flow'],
  [Server, 'GPU 서버 상태', '#servers', 'actual-servers'],
  [Database, 'GPU 자원 현황', '#factors', 'actual-factors'],
  [GitBranch, '서버 선택 근거', '#routing', 'actual-routing'],
  [Terminal, '최근 분배 기록', '#request-logs', 'actual-request-logs'],
  [Clock3, '실제 요청 결과', '#completions', 'actual-completions'],
]
const sectionTarget = Object.fromEntries(SECTIONS.map(([, , href, id]) => [href, id]))

// The solution console is the landing page; old dashboard links (#overview, #live-flow …) keep working.
const currentHash = () => window.location.hash || '#console/overview'
const pageFor = hash => hash === '#analysis' ? 'analysis' : hash.startsWith('#console') ? 'console' : 'dashboard'
const consoleTab = hash => (hash.match(/^#console\/([a-z]+)/) || [])[1] || 'overview'

export default function App() {
  const [hash, setHash] = useState(currentHash)
  const [menu, setMenu] = useState(false)
  const page = pageFor(hash)
  // The live dashboard group stays folded while working in the console, so the console menu fits on screen.
  const [dashOpen, setDashOpen] = useState(page !== 'console')
  useEffect(() => { if (page !== 'console') setDashOpen(true) }, [page])
  useEffect(() => {
    const update = () => setHash(currentHash())
    window.addEventListener('hashchange', update)
    return () => window.removeEventListener('hashchange', update)
  }, [])
  useEffect(() => {
    if (page !== 'dashboard') return
    // The dashboard mounts asynchronously; wait a frame so the section exists.
    const frame = requestAnimationFrame(() => document.getElementById(sectionTarget[hash] || 'overview')?.scrollIntoView({block: 'start'}))
    return () => cancelAnimationFrame(frame)
  }, [hash, page])
  const link = (href, label, Icon, current) => <a href={href} key={href} className={current ? 'active' : ''}
    aria-current={current ? 'page' : undefined} onClick={() => setMenu(false)}><Icon size={18}/>{label}</a>
  const tabLabel = (TABS.find(([key]) => key === consoleTab(hash)) || [])[1]
  const sectionLabel = (SECTIONS.find(([, , href]) => href === hash) || [])[1]
  const title = page === 'console' ? (hash.startsWith('#console/invite/') ? '팀 초대' : tabLabel || '시작하기')
    : page === 'analysis' ? '상세 분석' : sectionLabel || '대시보드'
  const area = page === 'console' ? '솔루션 콘솔' : '운영 대시보드'
  useEffect(() => { document.title = `${title} · QLess` }, [title])
  return <div className={`app-shell integrated-dashboard ${menu ? 'menu-open' : ''}`}>
    <aside>
      <a className="brand" href="#console/overview" onClick={() => setMenu(false)}><span aria-hidden="true">Q</span><div>QLess<small>AI 서버 로드밸런서</small></div></a>
      <nav aria-label="솔루션 콘솔 메뉴"><p>솔루션 콘솔</p>
        {TABS.map(([key, label, Icon]) => link(`#console/${key}`, label, Icon, page === 'console' && consoleTab(hash) === key))}
      </nav>
      <nav className="analysis-nav" aria-label="운영 대시보드 메뉴">
        <button type="button" className="nav-group-toggle" aria-expanded={dashOpen} onClick={() => setDashOpen(x => !x)}>
          운영 대시보드<ChevronDown size={14} aria-hidden="true"/></button>
        {dashOpen && <>
          {SECTIONS.map(([Icon, label, href]) => link(href, label, Icon, page === 'dashboard' && hash === href))}
          {link('#analysis', '상세 분석', Activity, page === 'analysis')}
        </>}
      </nav>
    </aside>
    <main className="simulation-app" id="overview"><header>
      <button className="mobile-menu" aria-label="메뉴 열기" aria-expanded={menu} onClick={() => setMenu(x => !x)}><Menu/></button>
      <div className="title"><p className="title-area">{area}</p><h1>{title}</h1></div>
    </header>
      {page === 'dashboard' && <div className="content"><ActualDashboard/></div>}
      {page === 'analysis' && <div className="content"><RoutingAnalysis/></div>}
      {page === 'console' && <div className="content"><React.Suspense fallback={<p>콘솔을 불러오는 중입니다…</p>}><ConsoleApp/></React.Suspense></div>}
    </main>
  </div>
}
