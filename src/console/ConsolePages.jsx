import React, {useEffect, useMemo, useRef, useState} from 'react'
import {API_ROOT} from '../apiRoot.js'
import {ArrowRight, CheckCircle2, Circle, CircleSlash, KeyRound, Loader2, Plus, Printer, Send, Trash2, Upload, XCircle} from 'lucide-react'
import {ALERT_STATUS, call, CLUSTER, date, duration, HEALTH, INSTALL, ms, number, SEVERITY, when} from './api.js'

const go = tab => { window.location.hash = `#console/${tab}` }

function useAction() {
  const [busy, setBusy] = useState(''), [error, setError] = useState(''), [notice, setNotice] = useState('')
  async function run(key, task, success) {
    setBusy(key); setError(''); setNotice('')
    try { const result = await task(); if (success) setNotice(success); return result }
    catch (e) { setError(e.message); return undefined }
    finally { setBusy('') }
  }
  return {busy, error, notice, run, setError, setNotice}
}

const Feedback = ({action}) => <>
  {action.error && <p className="console-error" role="alert">{action.error}</p>}
  {action.notice && <p className="console-notice" role="status">{action.notice}</p>}
</>

const Chip = ({kind, children}) => <span className={`console-chip ${kind || ''}`}>{children}</span>

function NeedCluster({cluster, children}) {
  if (cluster) return children
  return <section className="routing-analysis-card"><h3>클러스터가 없습니다</h3><p>먼저 클러스터를 만들고 서버를 등록해 주세요.</p>
    <button className="console-primary" onClick={() => go('overview')}>시작하기로 이동</button></section>
}

function NeedActive({cluster, children}) {
  if (cluster?.status === 'active' || cluster?.status === 'degraded') return children
  return <section className="routing-analysis-card"><h3>설치·배포가 필요합니다</h3>
    <p>{cluster?.name} 클러스터는 아직 {CLUSTER[cluster?.status] || '설치 전'} 상태입니다. 설치·배포를 마치면 요청을 보낼 수 있습니다.</p>
    <button className="console-primary" onClick={() => go('deploy')}>설치·배포로 이동</button></section>
}

// ---------- overview ----------

export function OverviewPage({me, clusters, setClusterId, refresh}) {
  const action = useAction()
  const done = me.onboarding.filter(step => step.done).length
  const next = me.onboarding.find(step => !step.done)
  // 'cluster' is done on this page, so that step scrolls to the create section instead of switching pages.
  const open = key => key === 'cluster' ? document.getElementById('console-create-cluster')?.scrollIntoView({behavior: 'smooth', block: 'start'}) : go(targets[key])
  const targets = {profile: 'settings', cluster: 'overview', servers: 'clusters', deploy: 'deploy', loadtest: 'loadtest', chat: 'playground', rag: 'knowledge'}
  async function create(kind) {
    const created = await action.run(kind, () => kind === 'empty'
      ? call('/clusters', {body: {name: `클러스터 ${clusters.length + 1}`}})
      : call(`/clusters/preset/${kind}`, {method: 'POST'}))
    if (created) { setClusterId(created.id); await refresh(); go('clusters') }
  }
  return <>
    <section className="routing-analysis-card">
      <div className="console-heading"><div><h3>도입 단계</h3><p>{done === me.onboarding.length ? '모든 단계를 마쳤습니다. 운영 보고서와 알림으로 계속 관리하세요.' : `${me.onboarding.length}단계 중 ${done}단계 완료`}</p></div>
        {next && <button type="button" className="console-primary" onClick={() => open(next.key)}>다음: {next.label}<ArrowRight size={15} aria-hidden="true"/></button>}</div>
      <div className="console-progress" role="progressbar" aria-valuemin={0} aria-valuemax={me.onboarding.length} aria-valuenow={done} aria-label="도입 진행률">
        <span style={{width: `${Math.round(done / me.onboarding.length * 100)}%`}}/></div>
      <ol className="console-steps">{me.onboarding.map((step, index) => <li key={step.key}>
        <button type="button" onClick={() => open(step.key)} className={step.done ? 'done' : step === next ? 'next' : ''} aria-current={step === next ? 'step' : undefined}>
          {step.done ? <CheckCircle2 size={20} aria-hidden="true"/> : <span className="console-step-no" aria-hidden="true">{index + 1}</span>}
          <span>{step.label}{step.done ? <small>완료</small> : step === next ? <small>지금 할 단계</small> : null}</span>
        </button></li>)}</ol>
    </section>
    <section className="routing-analysis-card" id="console-create-cluster">
      <h3>클러스터 만들기</h3>
      <p>클러스터는 로드밸런서 1대와 그 아래 GPU 서버들로 구성됩니다. 만든 뒤에도 서버를 자유롭게 추가·삭제할 수 있습니다.</p>
      <div className="console-cards three">
        {me.qless_preset && <article><h4>QLess 운영 클러스터</h4><p>우리 서버(ai·ai1·ai2)와 운영 로드밸런서를 불러옵니다. 모델이 이미 설치되어 있어 설치 단계는 건너뛰거나 시연만 합니다.</p>
          <button className="console-primary" disabled={Boolean(action.busy) || !['owner', 'admin'].includes(me.user.role)} onClick={() => create('qless')}>{action.busy === 'qless' ? '불러오는 중…' : '불러오기'}</button></article>}
        <article><h4>데모 클러스터</h4><p>A100 1대·L4 2대 가상 서버로 설치부터 분배 테스트까지 바로 체험합니다. 실제 서버에는 명령을 보내지 않습니다.</p>
          <button className="console-secondary" disabled={Boolean(action.busy)} onClick={() => create('demo')}>{action.busy === 'demo' ? '만드는 중…' : '데모 만들기'}</button></article>
        <article><h4>빈 클러스터</h4><p>우리 회사 서버를 직접 등록합니다. 로드밸런서를 지정하고 GPU 서버를 추가해 주세요.</p>
          <button className="console-secondary" disabled={Boolean(action.busy)} onClick={() => create('empty')}>{action.busy === 'empty' ? '만드는 중…' : '빈 클러스터 만들기'}</button></article>
      </div>
      <Feedback action={action}/>
    </section>
    {clusters.length > 0 && <section className="routing-analysis-card">
      <h3>운영 중인 클러스터</h3>
      <div className="console-cards">{clusters.map(c => <article key={c.id} className="console-cluster-card">
        <div className="console-heading"><h4>{c.name}</h4><Chip kind={c.status === 'active' ? 'ok' : c.status === 'degraded' ? 'bad' : 'muted'}>{CLUSTER[c.status]}</Chip></div>
        <dl className="console-dl">
          <div><dt>로드밸런서</dt><dd>{c.lb || '미지정'}</dd></div>
          <div><dt>정상 GPU 서버</dt><dd>{c.healthy_workers}/{c.workers}대</dd></div>
          <div><dt>24시간 요청</dt><dd>{number(c.requests_24h)}건</dd></div>
          <div><dt>평균 응답</dt><dd>{ms(c.avg_latency_ms)}</dd></div>
        </dl>
        <p className="console-muted">{c.model} · {c.policy_label}{c.open_alerts ? ` · 열린 알림 ${c.open_alerts}건` : ''}</p>
        <button className="console-secondary" onClick={() => {setClusterId(c.id); go('clusters')}}>관리</button>
      </article>)}</div>
    </section>}
  </>
}

// ---------- clusters & servers ----------

function Metrics({server}) {
  if (server.role === 'lb') return server.running != null ? <span>처리 중 {number(server.running)}건</span> : '—'
  if (server.metrics_at == null) return <small>{server.endpoint ? '수집 대기' : '가상 서버'}</small>
  const stale = Date.now() / 1000 - server.metrics_at > 60
  return <div className={`console-metrics ${stale ? 'stale' : ''}`}>
    <span>GPU {server.gpu_util == null ? '—' : `${number(server.gpu_util)}%`}</span>
    <span title="모델을 띄울 때 미리 잡아 두는 메모리라 요청이 없어도 높게 보입니다. 정상입니다.">메모리 {server.gpu_mem_pct == null ? '—' : `${number(server.gpu_mem_pct)}%`} · 사전 할당</span>
    <span>대기 {server.waiting == null ? '—' : number(server.waiting)} · 실행 {server.running == null ? '—' : number(server.running)}</span>
    <small>{stale ? '마지막 수집 ' : ''}{when(server.metrics_at)}</small>
  </div>
}

const emptyServer = {name: '', role: 'worker', host: '', ssh_port: 22, ssh_user: 'ubuntu', gpu: 'A10G', gpu_count: 1, weight: 1, endpoint: '', preinstalled: false, ssh_key_id: null}

function ServerForm({initial, me, keys = [], onSubmit, onCancel, submitLabel, lockRole, onKeyCreated}) {
  const [form, setForm] = useState(initial)
  const [keyForm, setKeyForm] = useState(null), [newKey, setNewKey] = useState(null), [keyBusy, setKeyBusy] = useState(false), [keyError, setKeyError] = useState('')
  async function createKey() {
    setKeyBusy(true); setKeyError('')
    try {
      const created = await call('/ssh-keys', {body: {name: keyForm.name.trim(), private_key: keyForm.upload ? keyForm.private_key : undefined}})
      await onKeyCreated()
      setForm(previous => ({...previous, ssh_key_id: created.id}))
      setNewKey({...created, name: keyForm.name.trim(), install: keyForm.upload ? '' : created.install}); setKeyForm(null)
    } catch (e) { setKeyError(e.message) } finally { setKeyBusy(false) }
  }
  const set = (key, cast = value => value) => event => setForm(previous => ({...previous, [key]: cast(event.target.type === 'checkbox' ? event.target.checked : event.target.value)}))
  return <form className="console-form console-server-form" onSubmit={event => {event.preventDefault(); onSubmit(form)}}>
    <div className="console-row">
      <label>서버 이름<input value={form.name} onChange={set('name')} required maxLength={40} placeholder="gpu-01"/></label>
      {!lockRole && <label>역할<select value={form.role} onChange={set('role')}><option value="worker">GPU 서버 (모델 실행)</option><option value="lb">로드밸런서</option></select></label>}
      <label>서버 IP 또는 도메인<input value={form.host} onChange={set('host')} required maxLength={253} placeholder="예: 203.0.113.21"/></label>
    </div>
    <div className="console-row">
      <label>SSH 포트<input type="number" min="1" max="65535" value={form.ssh_port} onChange={set('ssh_port', Number)} required/></label>
      <label>SSH 사용자<input value={form.ssh_user} onChange={set('ssh_user')} required pattern={'[a-z_][a-z0-9_\\-]*'} maxLength={32}/></label>
      {form.role === 'worker' && <>
        <label>GPU<select value={form.gpu} onChange={set('gpu')}>{me.gpus.map(g => <option key={g}>{g}</option>)}</select></label>
        <label>GPU 수<input type="number" min="1" max="16" value={form.gpu_count} onChange={set('gpu_count', Number)}/></label>
        <label>처리 비중<input type="number" min="0.1" max="100" step="0.1" value={form.weight} onChange={set('weight', Number)}/></label>
      </>}
    </div>
    {form.role === 'worker' && <label>모델 주소 (선택)<input value={form.endpoint} onChange={set('endpoint')} maxLength={200} placeholder="예: http://10.0.1.21:8000"/>
      <small>이 서버에서 이미 돌아가는 AI 모델의 주소입니다. 넣으면 실제로 요청을 보내고, 비워 두면 GPU 성능으로 계산한 가상 서버로 동작합니다.</small></label>}
    <fieldset className="console-fieldset"><legend>SSH 접속 키</legend>
      <div className="console-row">
        <label className="grow">이 서버에 접속할 SSH 키<select value={form.ssh_key_id ?? ''} onChange={e => setForm(previous => ({...previous, ssh_key_id: e.target.value ? Number(e.target.value) : null}))}>
          <option value="">지정 안 함 (시연 설치만)</option>{keys.map(k => <option key={k.id} value={k.id}>{k.name} · {k.fingerprint.slice(0, 20)}…</option>)}</select></label>
        {onKeyCreated && !newKey && <button type="button" className="console-secondary" onClick={() => setKeyForm(x => x ? null : {name: form.name ? `${form.name} 키` : '', private_key: '', upload: false})}><KeyRound size={15}/>새 SSH 키 등록</button>}
      </div>
      {keyForm && !newKey && <div className="console-subform">
        <div className="console-row">
          <label className="grow">키 이름<input maxLength={40} value={keyForm.name} onChange={e => setKeyForm({...keyForm, name: e.target.value})} placeholder="예: gpu-01 배포 키"/></label>
          <label className="console-check"><input type="checkbox" checked={keyForm.upload} onChange={e => setKeyForm({...keyForm, upload: e.target.checked})}/>가지고 있는 개인키 올리기</label>
        </div>
        {keyForm.upload && <label>개인키 파일 내용 (암호가 걸리지 않은 키)<textarea rows="5" value={keyForm.private_key} onChange={e => setKeyForm({...keyForm, private_key: e.target.value})} placeholder="-----BEGIN OPENSSH PRIVATE KEY-----" spellCheck="false"/></label>}
        <small>{keyForm.upload ? '개인키는 암호화해 저장하고 다시 보여주지 않습니다.' : '새 키 쌍을 만들고, 서버에 넣을 공개키 명령을 보여드립니다.'}</small>
        {keyError && <p className="console-error" role="alert">{keyError}</p>}
        <div className="console-actions"><button type="button" className="console-primary" disabled={keyBusy || !keyForm.name.trim() || (keyForm.upload && !keyForm.private_key.trim())} onClick={createKey}>
          <KeyRound size={15}/>{keyBusy ? '등록 중…' : keyForm.upload ? '키 등록' : '새 키 만들기'}</button>
          <button type="button" className="console-ghost" onClick={() => setKeyForm(null)}>취소</button></div>
      </div>}
      {newKey && <div className="console-subform">
        <p className="console-notice">‘{newKey.name}’ 키를 이 서버에 지정했습니다.{newKey.install ? ` 아래 명령을 서버(${form.ssh_user}@${form.host || '서버 주소'})에서 한 번 실행해 공개키를 등록해 주세요.` : ''}</p>
        {newKey.install && <div className="console-copy"><span>서버에 접속해 이 명령을 한 번 실행하세요 · 키 확인값 {newKey.fingerprint}</span><code>{newKey.install}</code>
          <button type="button" className="console-ghost" onClick={() => navigator.clipboard?.writeText(newKey.install).catch(() => {})}>복사</button></div>}
      </div>}
      {!me.ssh_enabled && <small>지금 이 콘솔은 실제 서버 접속이 꺼져 있어, 키를 지정해도 설치·배포는 화면 시연으로만 진행됩니다.</small>}
    </fieldset>
    <label className="console-check"><input type="checkbox" checked={form.preinstalled} onChange={set('preinstalled')}/>AI 모델이 이미 설치된 서버 (설치 단계를 건너뜀)</label>
    <div className="console-actions"><button className="console-primary">{submitLabel}</button>{onCancel && <button type="button" className="console-ghost" onClick={onCancel}>취소</button>}</div>
  </form>
}

export function ClustersPage({me, cluster, refresh, setClusterId}) {
  const action = useAction()
  const [adding, setAdding] = useState(false), [editing, setEditing] = useState(null)
  const [settings, setSettings] = useState(null), [keys, setKeys] = useState([])
  const admin = ['owner', 'admin'].includes(me.user.role), operator = admin || me.user.role === 'operator'
  const loadKeys = () => call('/ssh-keys').then(setKeys).catch(() => {})
  useEffect(() => { if (admin) loadKeys() }, [admin])
  useEffect(() => { if (cluster) setSettings({name: cluster.name, model: cluster.model, policy: cluster.policy, max_per_server: cluster.max_per_server, max_auto: cluster.max_auto !== 0}) }, [cluster?.id, cluster?.name, cluster?.model, cluster?.policy, cluster?.max_per_server, cluster?.max_auto])
  if (!cluster || !settings) return <NeedCluster cluster={cluster}/>
  const qless = cluster.gateway_kind === 'qless'
  const mutate = async (key, task, success) => { const result = await action.run(key, task, success); if (result !== undefined) await refresh(); return result }
  return <>
    <section className="routing-analysis-card">
      <div className="console-heading"><div><h3>{cluster.name}</h3><p>{CLUSTER[cluster.status]} · 로드밸런서 {cluster.lb || '미지정'} · GPU 서버 {cluster.workers}대</p></div>
        {admin && <button className="console-danger" disabled={Boolean(action.busy)} onClick={async () => {
          if (!window.confirm(`${cluster.name} 클러스터와 서버·요청·알림 기록을 모두 삭제합니다. 되돌릴 수 없습니다. 계속할까요?`)) return
          if (await mutate('delete-cluster', () => call(`/clusters/${cluster.id}`, {method: 'DELETE'}))) setClusterId(null)
        }}><Trash2 size={15}/>클러스터 삭제</button>}</div>
      {qless && <p className="console-notice">실제 운영 중인 QLess 로드밸런서({cluster.gateway_url})에 연결된 클러스터입니다. 요청을 어느 서버로 보낼지는 운영 로드밸런서가 GPU 상태를 보고 정합니다.</p>}
      <form className="console-form" onSubmit={event => {event.preventDefault(); mutate('settings', () => call(`/clusters/${cluster.id}`, {method: 'PATCH', body: settings}), '클러스터 설정을 저장했습니다. 설치·배포를 다시 실행하면 로드밸런서에 반영됩니다.')}}>
        <div className="console-row">
          <label>클러스터 이름<input value={settings.name} maxLength={40} required onChange={e => setSettings({...settings, name: e.target.value})}/></label>
          <label>모델<input list="console-models" value={settings.model} maxLength={120} required onChange={e => setSettings({...settings, model: e.target.value})}/>
            <datalist id="console-models">{me.models.map(m => <option key={m} value={m}/>)}</datalist></label>
        </div>
        <div className="console-row">
          <label>분배 정책<select value={settings.policy} disabled={qless} onChange={e => setSettings({...settings, policy: e.target.value})}>
            {Object.entries(me.policies).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></label>
        </div>
        <details className="console-advanced">
          <summary>고급 설정 · 서버당 동시 처리 수 {settings.max_auto ? '(GPU에 맞춰 자동)' : `(${settings.max_per_server}건 고정)`}</summary>
          <p className="console-muted">GPU 서버 1대가 한꺼번에 처리하는 요청 수입니다. 이 수를 넘는 요청은 다른 서버로 가거나 잠시 줄을 서서 기다립니다. 모르면 자동으로 두세요.</p>
          <label className="console-check"><input type="checkbox" checked={settings.max_auto} onChange={e => setSettings({...settings, max_auto: e.target.checked})}/>GPU 종류와 개수에 맞춰 자동으로 정하기 (권장)</label>
          {settings.max_auto
            ? cluster.servers.some(s => s.role === 'worker') && <ul className="console-limit-list">{cluster.servers.filter(s => s.role === 'worker').map(s =>
                <li key={s.id}><strong>{s.name}</strong> · {s.gpu || 'GPU 미지정'} × {s.gpu_count} → 동시 {s.recommended_limit}건</li>)}</ul>
            : <label>모든 GPU 서버에 같은 값 사용<input type="number" min="1" max="64" value={settings.max_per_server} onChange={e => setSettings({...settings, max_per_server: Number(e.target.value)})}/></label>}
          <small>바꾼 값은 설치·배포를 다시 실행하면 로드밸런서와 GPU 서버에 반영됩니다.</small>
        </details>
        <div className="console-actions"><button className="console-primary" disabled={Boolean(action.busy) || !admin}>{action.busy === 'settings' ? '저장 중…' : '설정 저장'}</button>{!admin && <small className="console-muted">설정 변경은 관리자 이상만 할 수 있습니다.</small>}</div>
      </form>
      <Feedback action={action}/>
    </section>
    <section className="routing-analysis-card">
      <div className="console-heading"><div><h3>서버</h3><p>로드밸런서 1대와 그 아래 GPU 서버를 관리합니다. 서버를 추가하면 설치·배포에서 설치 과정을 진행합니다.</p></div>
        {admin && <button className="console-primary" onClick={() => {setAdding(x => !x); setEditing(null)}}><Plus size={15}/>서버 추가</button>}</div>
      {adding && <ServerForm me={me} keys={keys} onKeyCreated={loadKeys} initial={{...emptyServer, role: cluster.lb ? 'worker' : 'lb'}} submitLabel="등록"
        onCancel={() => setAdding(false)}
        onSubmit={async form => { if (await mutate('add', () => call(`/clusters/${cluster.id}/servers`, {body: form}), `${form.name} 서버를 등록했습니다.`)) setAdding(false) }}/>}
      <div className="routing-analysis-table console-table"><table>
        <thead><tr><th scope="col">서버</th><th scope="col">역할</th><th scope="col">주소</th><th scope="col">GPU</th><th scope="col">실시간 지표</th><th scope="col">설치</th><th scope="col">상태</th><th scope="col">관리</th></tr></thead>
        <tbody>{cluster.servers.map(s => <React.Fragment key={s.id}><tr>
          <th scope="row">{s.name}{s.endpoint && <small>실제 모델 연결</small>}</th>
          <td>{s.role === 'lb' ? <Chip kind="info">로드밸런서</Chip> : `처리 비중 ${number(s.weight)}`}</td>
          <td>{s.ssh_user}@{s.host}:{s.ssh_port}</td>
          <td>{s.role === 'worker' ? `${s.gpu || '—'} × ${s.gpu_count}` : '—'}{s.tokens_per_second && <small>초당 {number(s.tokens_per_second)}토큰</small>}{s.limit && <small>동시 {s.limit}건</small>}</td>
          <td><Metrics server={s}/></td>
          <td className="console-nowrap">{INSTALL[s.install_state] || s.install_state}{s.preinstalled ? <small>사전 설치</small> : null}{s.ssh_key_id ? <small>접속 키 있음</small> : null}{s.host_fingerprint ? <small title={s.host_fingerprint}>호스트 키 기록됨</small> : null}</td>
          <td><Chip kind={HEALTH[s.health]?.[1]}>{HEALTH[s.health]?.[0]}</Chip>{s.fault ? <small>장애 주입 중</small> : s.health_detail && <small>{s.health_detail}</small>}</td>
          <td className="console-row-actions">
            {admin && <button type="button" onClick={() => {setEditing(editing === s.id ? null : s.id); setAdding(false)}}>수정</button>}
            {admin && s.role === 'worker' && <button type="button" onClick={() => mutate('lb', () => call(`/clusters/${cluster.id}`, {method: 'PATCH', body: {lb_server_id: s.id}}), `${s.name}을(를) 로드밸런서로 지정했습니다.`)}>로드밸런서로 지정</button>}
            {operator && <button type="button" onClick={() => mutate('fault', () => call(`/servers/${s.id}/fault`, {body: {on: !s.fault}}), s.fault ? '장애 주입을 해제했습니다. 다음 상태 확인에서 복구됩니다.' : '장애를 주입했습니다. 다음 상태 확인에서 알림이 옵니다.')}>{s.fault ? '장애 해제' : '장애 주입'}</button>}
            {admin && <button type="button" className="danger" onClick={() => {
              if (window.confirm(`${s.name} 서버를 클러스터에서 삭제할까요? 설치된 프로그램은 서버에 남고, 분배 대상에서만 빠집니다.`))
                mutate('delete', () => call(`/servers/${s.id}`, {method: 'DELETE'}), `${s.name} 서버를 삭제했습니다.`)
            }}>삭제</button>}
          </td></tr>
          {editing === s.id && <tr><td colSpan="8"><ServerForm me={me} keys={keys} onKeyCreated={loadKeys} lockRole initial={{...emptyServer, ...s, gpu: s.gpu || 'A10G', endpoint: s.endpoint || '', preinstalled: Boolean(s.preinstalled)}} submitLabel="저장"
            onCancel={() => setEditing(null)}
            onSubmit={async form => {
              const {name, host, ssh_port, ssh_user, gpu, gpu_count, weight, endpoint, preinstalled, ssh_key_id} = form
              if (await mutate('edit', () => call(`/servers/${s.id}`, {method: 'PATCH', body: {name, host, ssh_port, ssh_user, gpu, gpu_count, weight, endpoint, preinstalled, ssh_key_id}}), '서버 정보를 저장했습니다.')) setEditing(null)
            }}/></td></tr>}
        </React.Fragment>)}</tbody>
      </table></div>
      {!cluster.servers.length && <p className="console-muted">등록된 서버가 없습니다. 로드밸런서부터 추가해 주세요.</p>}
    </section>
  </>
}

// ---------- deploy ----------

const STEP_ICON = {done: CheckCircle2, skipped: CircleSlash, failed: XCircle, running: Loader2, pending: Circle, cancelled: CircleSlash}
const STEP_LABEL = {done: '완료', skipped: '건너뜀', failed: '실패', running: '진행 중', pending: '대기', cancelled: '취소'}

function useJob(jobId, onFinish) {
  const [job, setJob] = useState(null)
  const finish = useRef(onFinish)
  finish.current = onFinish
  useEffect(() => {
    if (!jobId) return
    let alive = true, timer
    async function poll() {
      try {
        const data = await call(`/jobs/${jobId}`)
        if (!alive) return
        setJob(data)
        if (['succeeded', 'failed', 'cancelled'].includes(data.status)) { finish.current?.(data); return }
      } catch { /* retry */ }
      if (alive) timer = setTimeout(poll, 700)
    }
    poll()
    return () => { alive = false; clearTimeout(timer) }
  }, [jobId])
  return job
}

function LogTerminal({jobId, live}) {
  const [lines, setLines] = useState([]), [filter, setFilter] = useState(''), [follow, setFollow] = useState(true)
  const box = useRef(null), last = useRef(0)
  useEffect(() => { setLines([]); last.current = 0 }, [jobId])
  useEffect(() => {
    if (!jobId) return
    let alive = true, timer
    async function poll() {
      try {
        const data = await call(`/jobs/${jobId}/logs?after=${last.current}`)
        if (!alive) return
        if (data.lines.length) { last.current = data.last; setLines(previous => [...previous, ...data.lines].slice(-3000)) }
        if (data.lines.length === 800 || live) timer = setTimeout(poll, data.lines.length === 800 ? 50 : 800)
      } catch { if (alive) timer = setTimeout(poll, 2000) }
    }
    poll()
    return () => { alive = false; clearTimeout(timer) }
  }, [jobId, live])
  useEffect(() => { if (follow && box.current) box.current.scrollTop = box.current.scrollHeight }, [lines, follow])
  const servers = [...new Set(lines.map(l => l.server).filter(Boolean))]
  const shown = filter ? lines.filter(l => l.server === filter) : lines
  return <div className="console-terminal-wrap">
    <div className="console-heading"><strong>실시간 로그 {live && <Loader2 size={14} className="spin" aria-hidden="true"/>}</strong>
      <div className="console-actions">
        <label>서버<select value={filter} onChange={e => setFilter(e.target.value)}><option value="">전체</option>{servers.map(s => <option key={s}>{s}</option>)}</select></label>
        <label className="console-check"><input type="checkbox" checked={follow} onChange={e => setFollow(e.target.checked)}/>자동 스크롤</label>
      </div></div>
    <div ref={box} className="console-terminal" role="log" aria-live="off" tabIndex={0} aria-label="설치 로그">
      {shown.length ? shown.map(l => <div key={l.id} className={l.stream}><time>{new Date(l.at * 1000).toLocaleTimeString('ko-KR', {hour12: false})}</time><b>{l.server}</b><span>{l.line}</span></div>)
        : <p>아직 로그가 없습니다.</p>}
    </div>
  </div>
}

export function DeployPage({cluster, refresh, me}) {
  const action = useAction()
  const [demonstrate, setDemonstrate] = useState(true), [real, setReal] = useState(false), [jobId, setJobId] = useState(null), [history, setHistory] = useState([])
  const admin = ['owner', 'admin'].includes(me.user.role), operator = admin || me.user.role === 'operator'
  const canReal = admin && me.ssh_enabled && cluster?.gateway_kind !== 'qless'
  const missingKeys = (cluster?.servers || []).filter(s => !s.ssh_key_id).map(s => s.name)
  const job = useJob(jobId, refresh)
  useEffect(() => {
    if (!cluster) return
    call(`/clusters/${cluster.id}/jobs`).then(items => {
      setHistory(items)
      const running = items.find(j => j.kind === 'deploy' && ['queued', 'running'].includes(j.status)) || items.find(j => j.kind === 'deploy')
      setJobId(running?.id ?? null)
    }).catch(() => {})
  }, [cluster?.id, job?.status])
  if (!cluster) return <NeedCluster cluster={cluster}/>
  const groups = []
  for (const step of job?.steps || []) {
    const last = groups.at(-1)
    if (last?.server === step.server) last.steps.push(step)
    else groups.push({server: step.server, steps: [step]})
  }
  const running = job && ['queued', 'running'].includes(job.status)
  return <>
    <section className="routing-analysis-card">
      <h3>설치·배포</h3>
      <p>GPU 서버에 AI 모델({cluster.model})을 설치하고, 로드밸런서에 서버 목록을 알려 준 뒤 요청 나누기 테스트까지 진행합니다.</p>
      <ul className="console-bullets">
        <li><b>시연 설치</b>: 설치 순서와 명령을 화면으로만 보여 줍니다. 서버에는 아무것도 보내지 않습니다.</li>
        <li><b>실제 설치</b>: 등록한 접속 키(SSH 키)로 서버에 들어가 AI 모델과 QLess 프로그램을 설치하고 켜 둡니다. 진행 내용은 아래 기록에 실시간으로 나옵니다. 관리자 권한(sudo) 없이 사용자 폴더(~/qless)에 설치합니다.</li>
        <li>보안을 위해 처음 접속한 서버를 기억해 두고, 나중에 다른 서버로 바뀌어 있으면 접속을 멈춥니다.</li>
      </ul>
      <fieldset className="console-fieldset"><legend>설치 방식</legend>
        <label className="console-check"><input type="radio" name="deploy-mode" checked={!real} onChange={() => setReal(false)}/>시연 설치</label>
        <label className="console-check"><input type="radio" name="deploy-mode" checked={real} disabled={!canReal} onChange={() => setReal(true)}/>실제 설치 (서버에 접속)
          {!canReal && <small>{!admin ? ' · 관리자 이상만' : !me.ssh_enabled ? ' · 지금은 실제 서버 접속이 꺼져 있음' : ' · 운영 클러스터는 이미 설치됨'}</small>}</label>
        {!real && <label className="console-check"><input type="checkbox" checked={demonstrate} onChange={e => setDemonstrate(e.target.checked)}/>과정을 천천히 보여주기 (발표용)</label>}
        {real && missingKeys.length > 0 && <p className="console-error">접속 키가 없는 서버: {missingKeys.join(', ')} · ‘클러스터·서버’에서 서버의 ‘수정’을 눌러 접속 키를 만들거나 지정해 주세요.</p>}
      </fieldset>
      <div className="console-actions">
        <button className="console-primary" disabled={Boolean(action.busy) || running || !operator || (real && missingKeys.length > 0)} onClick={async () => {
          if (real && !window.confirm(`${cluster.name}의 서버 ${cluster.servers.length}대에 실제로 접속해 설치합니다. 모델 내려받기에 수십 분이 걸릴 수 있습니다. 진행할까요?`)) return
          const result = await action.run('deploy', () => call(`/clusters/${cluster.id}/deploy`, {body: {demonstrate, real}}))
          if (result) setJobId(result.job_id)
        }}>{running ? '진행 중…' : real ? '실제 설치 시작' : '시연 설치 실행'}</button>
        {running && operator && <button type="button" className="console-danger" onClick={() => action.run('cancel', () => call(`/jobs/${job.id}/cancel`, {method: 'POST'}), '취소를 요청했습니다.')}>작업 취소</button>}
        {!operator && <small className="console-muted">열람자는 설치를 실행할 수 없습니다.</small>}
      </div>
      <Feedback action={action}/>
    </section>
    {job && <section className="routing-analysis-card" aria-live="polite">
      <div className="console-heading"><h3>작업 #{job.id}</h3><Chip kind={job.status === 'succeeded' ? 'ok' : ['failed', 'cancelled'].includes(job.status) ? 'bad' : 'info'}>{{queued: '대기', running: '진행 중', succeeded: '완료', failed: '실패', cancelled: '취소됨'}[job.status]}</Chip></div>
      <p className="console-muted">시작 {when(job.created_at)}{job.finished_at ? ` · 종료 ${when(job.finished_at)}` : ''} · {job.options?.real ? '실제 설치' : job.options?.demonstrate ? '시연(천천히)' : '시연'}</p>
      <LogTerminal jobId={job.id} live={running}/>
      <div className="console-job">{groups.map((group, g) => <div key={g} className="console-job-group"><h4>{group.server}</h4><ol>
        {group.steps.map((step, i) => { const Icon = STEP_ICON[step.status]; return <li key={i} className={step.status}>
          <Icon size={18} className={step.status === 'running' ? 'spin' : ''} aria-hidden="true"/>
          <div><strong>{step.title}</strong><code>{step.command}</code>{step.detail && <small>{step.detail}</small>}</div>
          <em>{STEP_LABEL[step.status]}{step.seconds != null ? ` · ${number(step.seconds)}초` : ''}</em>
        </li> })}
      </ol></div>)}</div>
      {job.result?.loadtest && <p className="console-notice">분배 테스트 결과는 분배 테스트 화면에서도 확인할 수 있습니다.</p>}
    </section>}
    {history.length > 1 && <section className="routing-analysis-card"><h3>작업 기록</h3><ul className="console-history">{history.map(j =>
      <li key={j.id}><button type="button" onClick={() => setJobId(j.id)}>#{j.id} · {j.kind === 'deploy' ? '설치·배포' : '분배 테스트'} · {{queued: '대기', running: '진행 중', succeeded: '완료', failed: '실패', cancelled: '취소됨'}[j.status]}{j.options?.real ? ' · 실제 설치' : ''} · {when(j.created_at)}</button></li>)}</ul></section>}
  </>
}

// ---------- load test ----------

function LoadResult({result}) {
  const top = Math.max(1, ...result.policies.flatMap(p => p.servers.map(s => s.count)))
  const best = result.policies.length > 1 ? result.policies.reduce((a, b) => (a.p95_ms ?? Infinity) <= (b.p95_ms ?? Infinity) ? a : b) : null
  return <>
    {best && <p className="console-notice">같은 요청 {result.requests}건에서 느린 요청까지 가장 빨리 끝낸 방식: <strong>{best.policy_label}</strong> ({ms(best.p95_ms)})</p>}
    <div className="console-cards">{result.policies.map(p => <article key={p.policy}>
      <div className="console-heading"><h4>{p.policy_label}</h4>{p.simulated && <Chip kind="muted">가상 서버 포함</Chip>}</div>
      <dl className="console-dl">
        <div><dt>완료</dt><dd>{p.completed}/{p.requests}건</dd></div>
        <div><dt>응답 P50</dt><dd>{ms(p.p50_ms)}</dd></div>
        <div><dt>95% 응답 시간</dt><dd>{ms(p.p95_ms)}</dd></div>
        <div><dt>95% 대기 시간</dt><dd>{ms(p.queue_p95_ms)}</dd></div>
      </dl>
      <div className="console-bars">{p.servers.map(s => <div key={s.server}>
        <span>{s.server}</span><span>{s.count}건 · 95% 응답 {ms(s.p95_ms)}</span>
        <i className="analysis-track"><i style={{width: `${s.count / top * 100}%`}}/></i>
      </div>)}</div>
    </article>)}</div>
    <p className="console-muted">95% 응답 시간: 요청 100건 중 95건이 이 시간 안에 끝났다는 뜻입니다. 짧을수록 좋습니다. 가상 서버는 GPU 성능으로 계산한 값이고, 실제 모델이 연결된 서버는 실제로 잰 값입니다.</p>
  </>
}

export function LoadTestPage({cluster, me, refresh}) {
  const action = useAction()
  const [form, setForm] = useState({requests: 24, concurrency: 6, policies: ['qless_predicted', 'round_robin']})
  const [jobId, setJobId] = useState(null)
  const job = useJob(jobId, refresh)
  useEffect(() => {
    if (!cluster) return
    call(`/clusters/${cluster.id}/jobs`).then(items => {
      const found = items.find(j => j.kind === 'loadtest') || items.find(j => j.result?.loadtest)
      setJobId(found?.id ?? null)
    }).catch(() => {})
  }, [cluster?.id])
  if (!cluster) return <NeedCluster cluster={cluster}/>
  const qless = cluster.gateway_kind === 'qless'
  const result = job?.kind === 'loadtest' ? job.result : job?.result?.loadtest
  const running = job && ['queued', 'running'].includes(job.status)
  const toggle = key => setForm(previous => ({...previous, policies: previous.policies.includes(key) ? previous.policies.filter(p => p !== key) : [...previous.policies, key]}))
  return <NeedActive cluster={cluster}>
    <section className="routing-analysis-card">
      <h3>분배 테스트</h3>
      <p>예시 질문을 동시에 보내 서버별 분배 결과와 응답 시간을 확인합니다. 여러 정책을 고르면 같은 질문으로 차례대로 비교합니다.</p>
      {qless && <p className="console-notice">운영 로드밸런서를 쓰는 클러스터라 실제 사용자 요청 보호를 위해 최대 6건·동시 2건으로 제한하고, 정책은 운영 라우터 설정을 따릅니다.</p>}
      <form className="console-form" onSubmit={async event => {
        event.preventDefault()
        const res = await action.run('run', () => call(`/clusters/${cluster.id}/loadtest`, {body: form}))
        if (res) setJobId(res.job_id)
      }}>
        <div className="console-row">
          <label>요청 수<input type="number" min="1" max="200" value={form.requests} onChange={e => setForm({...form, requests: Number(e.target.value)})}/></label>
          <label>동시 요청<input type="number" min="1" max="32" value={form.concurrency} onChange={e => setForm({...form, concurrency: Number(e.target.value)})}/></label>
        </div>
        {!qless && <fieldset className="console-fieldset"><legend>비교할 분배 정책</legend>{Object.entries(me.policies).map(([key, label]) =>
          <label key={key} className="console-check"><input type="checkbox" checked={form.policies.includes(key)} onChange={() => toggle(key)}/>{label}</label>)}</fieldset>}
        <div className="console-actions"><button className="console-primary" disabled={running || Boolean(action.busy) || (!qless && !form.policies.length)}>{running ? '테스트 중…' : '분배 테스트 실행'}</button></div>
      </form>
      <Feedback action={action}/>
    </section>
    {running && <section className="routing-analysis-card" aria-live="polite"><p><Loader2 size={16} className="spin"/> 요청을 보내는 중입니다…</p></section>}
    {job?.status === 'failed' && <section className="routing-analysis-card"><p className="console-error">테스트 실패: {job.result?.error}</p></section>}
    {result?.policies && <section className="routing-analysis-card"><h3>결과 · 작업 #{job.id}</h3><LoadResult result={result}/></section>}
  </NeedActive>
}

// ---------- playground ----------

export function PlaygroundPage({cluster, me}) {
  const action = useAction()
  const [prompt, setPrompt] = useState(''), [policy, setPolicy] = useState(''), [result, setResult] = useState(null), [log, setLog] = useState([])
  const load = () => cluster && call(`/clusters/${cluster.id}/requests`).then(setLog).catch(() => {})
  useEffect(() => { load() }, [cluster?.id])
  if (!cluster) return <NeedCluster cluster={cluster}/>
  const qless = cluster.gateway_kind === 'qless'
  return <NeedActive cluster={cluster}>
    <section className="routing-analysis-card">
      <h3>AI 요청 보내기</h3>
      <p>질문을 입력하면 {cluster.lb || '로드밸런서'}가 분배 정책으로 GPU 서버를 고르고, 그 서버의 모델이 답합니다. 왜 그 서버를 골랐는지도 함께 보여 줍니다.</p>
      <form className="console-form" onSubmit={async event => {
        event.preventDefault()
        const res = await action.run('send', () => call(`/clusters/${cluster.id}/chat`, {body: {prompt, policy: policy || undefined}}))
        if (res) { setResult(res); load() }
      }}>
        <label>질문<textarea rows="3" value={prompt} maxLength={2000} required onChange={e => setPrompt(e.target.value)} placeholder="예: 로드밸런서는 왜 필요한가요? 짧게 답해줘."/></label>
        <div className="console-actions">
          {!qless && <label>이번 요청의 정책<select value={policy} onChange={e => setPolicy(e.target.value)}><option value="">클러스터 기본값 ({me.policies[cluster.policy]})</option>
            {Object.entries(me.policies).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></label>}
          <button className="console-primary" disabled={Boolean(action.busy) || !prompt.trim()}><Send size={15}/>{action.busy ? '처리 중…' : '보내기'}</button>
        </div>
      </form>
      <Feedback action={action}/>
    </section>
    {result && <section className="routing-analysis-card" aria-live="polite">
      <div className="console-heading"><h3>{result.server || '배정 서버 미확인'}에서 처리</h3>
        <Chip kind={result.status === 'completed' ? 'ok' : 'bad'}>{result.status === 'completed' ? '완료' : '실패'}</Chip>{result.simulated && <Chip kind="muted">가상 서버 응답</Chip>}</div>
      <dl className="console-dl">
        <div><dt>선택 이유</dt><dd>{result.reason}</dd></div>
        <div><dt>줄 서서 기다린 시간</dt><dd>{ms(result.queue_ms)}</dd></div>
        <div><dt>처리 시간</dt><dd>{ms(result.latency_ms)}</dd></div>
        <div><dt>예상·실제 답변 길이</dt><dd>{number(result.predicted_tokens)} / {number(result.output_tokens)} 토큰</dd></div>
      </dl>
      <p className="console-muted">{result.policy_label}</p>
      {result.candidates?.length > 0 && <div className="routing-analysis-table console-table"><table aria-label="후보 서버 비교">
        <thead><tr><th scope="col">후보 서버</th><th scope="col">처리 중</th><th scope="col">처리 속도</th><th scope="col">예상 완료</th><th scope="col">선택</th></tr></thead>
        <tbody>{result.candidates.map(c => <tr key={c.server_id} className={c.server_id === result.server_id ? 'picked' : ''}><th scope="row">{c.server}</th><td>{c.inflight}건{c.full ? ' (가득 참)' : ''}</td><td>{number(c.tokens_per_second)} tok/s</td><td>{number(c.expected_seconds)}초</td><td>{c.server_id === result.server_id ? '✓' : ''}</td></tr>)}</tbody>
      </table></div>}
      <div className="console-answer">{result.answer}</div>
    </section>}
    {log.length > 0 && <section className="routing-analysis-card"><h3>최근 요청 기록</h3><div className="routing-analysis-table console-table"><table>
      <thead><tr><th scope="col">시각</th><th scope="col">경로</th><th scope="col">서버</th><th scope="col">대기</th><th scope="col">처리</th><th scope="col">상태</th></tr></thead>
      <tbody>{log.slice(0, 15).map(r => <tr key={r.id}><th scope="row">{when(r.created_at)}</th><td>{{playground: 'AI 요청', loadtest: '분배 테스트', deploy: '배포 테스트', rag: '운영 도우미'}[r.source] || r.source}</td>
        <td>{r.server_name || '—'}{r.simulated ? <small>시뮬레이션</small> : null}</td><td>{ms(r.queue_ms)}</td><td>{ms(r.latency_ms)}</td><td>{r.status === 'completed' ? '완료' : '실패'}</td></tr>)}</tbody>
    </table></div></section>}
  </NeedActive>
}

// ---------- alerts ----------

const OPS_API = `${API_ROOT}/monitoring-local/ops`

function OpsInsights() {
  const [window_, setWindow] = useState('24h'), [source, setSource] = useState('local'), [data, setData] = useState(undefined), [open, setOpen] = useState(null)
  useEffect(() => {
    let alive = true
    fetch(`${OPS_API}/overview`, {method: 'POST', credentials: 'same-origin', cache: 'no-store', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({source, window: window_})})
      .then(r => r.ok ? r.json() : null).catch(() => null).then(value => { if (alive) setData(value) })
    return () => { alive = false }
  }, [window_, source])
  if (data === null) return null
  async function download() {
    const response = await fetch(`${OPS_API}/briefing.md`, {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({source, window: window_})})
    if (!response.ok) return
    const url = URL.createObjectURL(await response.blob())
    const link = Object.assign(document.createElement('a'), {href: url, download: `qless-briefing-${window_}.md`})
    document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000)
  }
  const fresh = data?.freshness
  return <section className="routing-analysis-card">
    <div className="console-heading"><div><h3>운영 기록 이상 징후</h3><p>QLess 서버 상태(3초마다 기록)와 요청 기록을 보고 이상한 점을 찾아 줍니다. 아주 잠깐 생긴 이상은 넘어가고, 여러 서버에 같은 때 생긴 이상은 하나로 묶어 보여 줍니다.</p></div>
      <div className="console-actions">
        <label>데이터<select value={source} onChange={e => setSource(e.target.value)}><option value="local">운영 기록</option><option value="example">예시 데이터</option></select></label>
        <div className="console-segment">{[['6h', '6시간'], ['24h', '24시간'], ['7d', '7일']].map(([key, label]) => <button key={key} type="button" aria-pressed={window_ === key} onClick={() => setWindow(key)}>{label}</button>)}</div>
        <button type="button" className="console-secondary" onClick={download} disabled={!data?.range}>브리핑 내려받기</button>
      </div></div>
    {data === undefined ? <p className="console-muted">판정 중…</p> : <>
      <p className={fresh.status === 'live' ? 'console-notice' : 'console-error'}>데이터 상태: {fresh.label}{fresh.newest ? ` · 마지막 기록 ${when(fresh.newest)}` : ''}{data.range ? ` · 판정 구간 ${data.range}` : ''}</p>
      {data.servers.length > 0 && <div className="routing-analysis-table console-table"><table>
        <thead><tr><th scope="col">서버</th><th scope="col">마지막 상태</th><th scope="col">가용률</th><th scope="col">평균 GPU 사용률</th><th scope="col">최대 대기</th><th scope="col">열린 경보</th></tr></thead>
        <tbody>{data.servers.map(s => <tr key={s.name}><th scope="row">{s.name}</th><td><Chip kind={s.healthy ? 'ok' : 'bad'}>{s.healthy ? '정상' : '응답 없음'}</Chip></td>
          <td>{number(s.availability_pct)}%</td><td>{s.avg_gpu_utilization == null ? '—' : `${number(s.avg_gpu_utilization)}%`}</td><td>{number(s.peak_waiting)}건</td><td>{s.open_alerts}</td></tr>)}</tbody>
      </table></div>}
      <p className="console-muted">긴급 {data.counts.critical} · 주의 {data.counts.warning} · 참고 {data.counts.info}</p>
      <ul className="console-alerts">{data.alerts.slice(0, 12).map(a => <li key={a.id}>
        <Chip kind={SEVERITY[a.severity]?.[1]}>{a.severity_label}</Chip>
        <div><strong>{a.title}</strong><p>{a.summary}</p><small>{a.when}{a.evidence.length ? ` · ${a.evidence.map(e => `${e.label} ${e.value}`).join(' · ')}` : ''}</small>
          {open === a.id && <ol className="console-checks">{a.checks.map((step, i) => <li key={i}>{step}</li>)}</ol>}</div>
        <div className="console-row-actions">{a.checks.length > 0 && <button type="button" aria-expanded={open === a.id} onClick={() => setOpen(open === a.id ? null : a.id)}>점검 순서</button>}</div>
      </li>)}</ul>
    </>}
  </section>
}

export function AlertsPage({refresh}) {
  const action = useAction()
  const [filter, setFilter] = useState('open'), [data, setData] = useState(null), [rules, setRules] = useState(null)
  const load = () => call(`/alerts?status=${filter}`).then(setData).catch(e => action.setError(e.message))
  useEffect(() => { load(); const timer = setInterval(load, 5000); return () => clearInterval(timer) }, [filter])
  useEffect(() => { call('/alert-rules').then(setRules).catch(() => {}) }, [])
  const act = async (id, verb) => { await action.run(verb + id, () => call(`/alerts/${id}/${verb}`, {method: 'POST'})); load(); refresh() }
  return <>
    <section className="routing-analysis-card">
      <div className="console-heading"><div><h3>알림</h3><p>서버가 응답하지 않거나 지연·오류가 기준을 넘으면 페이지 상단 알림과 이 목록에 표시합니다.</p></div>
        <div className="console-segment">{[['open', '처리 필요'], ['resolved', '해결됨'], ['all', '전체']].map(([key, label]) =>
          <button key={key} type="button" aria-pressed={filter === key} onClick={() => setFilter(key)}>{label}</button>)}</div></div>
      <Feedback action={action}/>
      {data && (data.alerts.length ? <ul className="console-alerts">{data.alerts.map(a => <li key={a.id} className={a.read ? '' : 'unread'}>
        <Chip kind={SEVERITY[a.severity]?.[1]}>{SEVERITY[a.severity]?.[0]}</Chip>
        <div><strong>{a.title}</strong><p>{a.message}</p><small>{when(a.created_at)} · {a.cluster_name || '전체'}{a.server_name ? ` · ${a.server_name}` : ''} · {ALERT_STATUS[a.status]}{a.resolved_at ? ` · ${duration(a.resolved_at - a.created_at)} 뒤 해결` : ''}</small></div>
        <div className="console-row-actions">
          {a.status === 'open' && <button type="button" onClick={() => act(a.id, 'ack')}>확인</button>}
          {a.status !== 'resolved' && <button type="button" onClick={() => act(a.id, 'resolve')}>해결 처리</button>}
        </div>
      </li>)}</ul> : <p className="console-muted">{filter === 'open' ? '처리할 알림이 없습니다.' : '알림이 없습니다.'}</p>)}
    </section>
    <OpsInsights/>
    {rules && <section className="routing-analysis-card">
      <h3>알림 규칙</h3>
      <p>알림은 페이지 안에서만 표시합니다. 상태 확인 주기마다 모든 운영 중 클러스터를 점검합니다.</p>
      <form className="console-form" onSubmit={event => {event.preventDefault(); action.run('rules', () => call('/alert-rules', {method: 'PUT', body: rules}), '알림 규칙을 저장했습니다.')}}>
        <fieldset className="console-fieldset"><legend>알림 종류</legend>
          {[['server_down', '서버·로드밸런서 응답 없음 (긴급)'], ['server_recovered', '서버 복구'], ['latency', '응답 지연 증가'], ['error_rate', '오류율 상승'], ['jobs', '설치·분배 테스트 완료']].map(([key, label]) =>
            <label key={key} className="console-check"><input type="checkbox" checked={rules[key]} onChange={e => setRules({...rules, [key]: e.target.checked})}/>{label}</label>)}
        </fieldset>
        <div className="console-row">
          <label>느림 알림 기준 (최근 50건 중 95%가 끝나는 시간, 밀리초)<input type="number" min="200" max="300000" value={rules.latency_p95_ms} onChange={e => setRules({...rules, latency_p95_ms: Number(e.target.value)})}/></label>
          <label>오류율 기준 (%)<input type="number" min="1" max="100" value={rules.error_rate_pct} onChange={e => setRules({...rules, error_rate_pct: Number(e.target.value)})}/></label>
          <label>상태 확인 주기 (초)<input type="number" min="3" max="600" value={rules.health_interval_seconds} onChange={e => setRules({...rules, health_interval_seconds: Number(e.target.value)})}/></label>
          <label>장애 판정 연속 실패 (회)<input type="number" min="1" max="10" value={rules.down_after_checks} onChange={e => setRules({...rules, down_after_checks: Number(e.target.value)})}/></label>
        </div>
        <div className="console-actions"><button className="console-primary" disabled={Boolean(action.busy)}>규칙 저장</button></div>
      </form>
    </section>}
  </>
}

// ---------- knowledge / RAG ----------

export function KnowledgePage({clusters}) {
  const action = useAction()
  const [docs, setDocs] = useState(null), [form, setForm] = useState({title: '', source: '런북', body: ''}), [adding, setAdding] = useState(false)
  const [question, setQuestion] = useState(''), [answer, setAnswer] = useState(null), [target, setTarget] = useState('')
  const load = () => call('/documents').then(setDocs).catch(e => action.setError(e.message))
  useEffect(() => { load() }, [])
  const usable = clusters.filter(c => ['active', 'degraded'].includes(c.status) && (c.gateway_kind === 'qless' || c.servers.some(s => s.endpoint && s.install_state === 'ready')))
  const examples = ['최근 어느 서버에서 대기 시간이 증가했나요?', 'GPU 메모리가 부족하면 어떻게 조치하나요?', 'ai1 장애 원인과 조치는?', '서버가 응답하지 않을 때 점검 순서는?']
  async function ask(text) {
    setQuestion(text)
    const result = await action.run('ask', () => call('/rag/ask', {body: {question: text, cluster_id: target ? Number(target) : undefined}}))
    if (result) setAnswer({...result, question: text})
  }
  async function readFile(event) {
    const file = event.target.files?.[0]
    if (!file) return
    if (file.size > 200_000) { action.setError('파일은 200KB 이하 텍스트만 올릴 수 있습니다.'); return }
    const text = await file.text()
    setForm({title: file.name.replace(/\.[^.]+$/, ''), source: '업로드 파일', body: text}); setAdding(true)
  }
  const renderAnswer = text => text.split(/(\[\d+\])/).map((part, i) => /^\[\d+\]$/.test(part) ? <sup key={i} className="console-cite">{part}</sup> : part)
  return <>
    <section className="routing-analysis-card">
      <h3>운영 도우미</h3>
      <p>등록한 런북·장애 보고서·로그와 이 콘솔의 알림·요청 기록에서 관련 내용을 찾아 근거 번호와 함께 답합니다.</p>
      <div className="console-suggestions">{examples.map(text => <button key={text} type="button" disabled={Boolean(action.busy)} onClick={() => ask(text)}>{text}</button>)}</div>
      <form className="console-form" onSubmit={event => {event.preventDefault(); ask(question)}}>
        <div className="console-row">
          <label className="grow">질문<input value={question} maxLength={500} required onChange={e => setQuestion(e.target.value)} placeholder="예: 지난 장애에서 무엇을 바꿨나요?"/></label>
          <label>답변 생성<select value={target} onChange={e => setTarget(e.target.value)}>
            <option value="">근거 문장 발췌 (모델 없이)</option>
            {usable.map(c => <option key={c.id} value={c.id}>{c.name}의 모델로 생성</option>)}</select></label>
        </div>
        {!usable.length && <small className="console-muted">실제 AI 모델이 연결된 클러스터를 배포하면 그 모델로 답변 문장을 만들어 줍니다.</small>}
        <div className="console-actions"><button className="console-primary" disabled={Boolean(action.busy) || question.trim().length < 2}><Send size={15}/>{action.busy === 'ask' ? '찾는 중…' : '질문하기'}</button></div>
      </form>
      <Feedback action={action}/>
      {answer && <article className="console-rag" aria-live="polite">
        <p className="console-muted">{answer.question} · {answer.mode === 'llm' ? `${answer.served_by.cluster} · ${answer.served_by.server} 모델이 생성` : answer.mode === 'extractive' ? '근거 문장 발췌' : '안내'}</p>
        {answer.fallback_reason && <p className="console-error">모델 생성에 실패해 근거 발췌로 답했습니다: {answer.fallback_reason}</p>}
        <div className="console-answer">{renderAnswer(answer.answer)}</div>
        {answer.hits.length > 0 && <ol className="console-hits">{answer.hits.map((hit, i) => <li key={i}>
          <strong>[{i + 1}] {hit.title}</strong> <small>{hit.source}{hit.sample ? ' · 예시' : ''} · 관련도 {number(hit.score)}</small>
          <p>{hit.text.length > 260 ? hit.text.slice(0, 260) + '…' : hit.text}</p></li>)}</ol>}
      </article>}
    </section>
    <section className="routing-analysis-card">
      <div className="console-heading"><div><h3>지식베이스 문서</h3><p>아직 문서가 없으면 예시 문서(점검 절차서, 장애 보고서, 주간 리포트, 로그)로 바로 써 볼 수 있습니다.</p></div>
        <div className="console-actions">
          <button className="console-secondary" disabled={Boolean(action.busy)} onClick={async () => { await action.run('samples', () => call('/documents-samples', {method: 'POST'}), '예시 문서 8개를 불러왔습니다.'); load() }}>예시 문서 불러오기</button>
          <label className="console-secondary console-file"><Upload size={15}/>텍스트 파일<input type="file" accept=".txt,.md,.log,.csv" onChange={readFile}/></label>
          <button className="console-primary" onClick={() => setAdding(x => !x)}><Plus size={15}/>직접 입력</button>
        </div></div>
      {adding && <form className="console-form" onSubmit={async event => {
        event.preventDefault()
        if (await action.run('add', () => call('/documents', {body: form}), '문서를 등록했습니다.')) { setForm({title: '', source: '런북', body: ''}); setAdding(false); load() }
      }}>
        <div className="console-row">
          <label className="grow">제목<input value={form.title} maxLength={120} required onChange={e => setForm({...form, title: e.target.value})}/></label>
          <label>종류<select value={form.source} onChange={e => setForm({...form, source: e.target.value})}>{['런북', '장애 보고서', '주간 리포트', '로그', '정책', '자산 정보', '업로드 파일', '직접 입력'].map(s => <option key={s}>{s}</option>)}</select></label>
        </div>
        <label>내용<textarea rows="8" value={form.body} minLength={10} maxLength={200000} required onChange={e => setForm({...form, body: e.target.value})}/></label>
        <div className="console-actions"><button className="console-primary">등록</button><button type="button" className="console-ghost" onClick={() => setAdding(false)}>취소</button></div>
      </form>}
      {docs && <div className="routing-analysis-table console-table"><table>
        <thead><tr><th scope="col">문서</th><th scope="col">종류</th><th scope="col">크기</th><th scope="col">관리</th></tr></thead>
        <tbody>
          {docs.live.map(d => <tr key={d.id}><th scope="row">{d.title}<small>운영 기록에서 자동 생성</small></th><td>{d.source}</td><td>{number(d.chars)}자</td><td>—</td></tr>)}
          {docs.documents.map(d => <tr key={d.id}><th scope="row">{d.title}{d.sample ? <small>예시</small> : null}</th><td>{d.source}</td><td>{number(d.chars)}자</td>
            <td className="console-row-actions"><button type="button" className="danger" onClick={async () => { if (window.confirm(`'${d.title}' 문서를 삭제할까요?`)) { await action.run('del', () => call(`/documents/${d.id}`, {method: 'DELETE'})); load() } }}>삭제</button></td></tr>)}
        </tbody></table>
        {!docs.documents.length && !docs.live.length && <p className="console-muted">문서가 없습니다. 예시 문서를 불러오거나 문서를 등록해 주세요.</p>}
      </div>}
    </section>
  </>
}

// ---------- report ----------

function summarize(report) {
  const servers = report.clusters.flatMap(c => c.servers.map(s => ({...s, cluster: c.name})))
  const total = servers.reduce((sum, s) => sum + s.current.requests, 0)
  const failed = servers.reduce((sum, s) => sum + s.current.failed, 0)
  const incidents = report.clusters.flatMap(c => c.incidents.map(i => ({...i, cluster: c.name})))
  const rising = servers.filter(s => s.current.p95_ms != null && s.previous.p95_ms != null && s.current.p95_ms > s.previous.p95_ms * 1.2)
  const lines = [
    `보고 기간 처리 요청 ${number(total)}건, 실패 ${number(failed)}건${total ? ` (성공률 ${number(100 - failed / total * 100)}%)` : ''}.`,
    incidents.length ? `장애·이상 ${incidents.length}건 발생, 그중 해결 ${incidents.filter(i => i.status === 'resolved').length}건.` : '기준을 넘은 장애·이상은 없었습니다.',
    rising.length ? `95% 응답 시간이 직전 기간보다 20% 이상 늘어난 서버: ${rising.map(s => `${s.cluster} ${s.server}(${ms(s.previous.p95_ms)} → ${ms(s.current.p95_ms)})`).join(', ')}.`
      : '직전 기간 대비 응답 시간이 크게 늘어난 서버는 없습니다.',
  ]
  return {servers, total, failed, incidents, lines}
}

async function downloadOpsPdf(profile, days, source, onProgress) {
  // The monitoring PDF (operating DB + server logs) takes its letterhead from the console profile.
  // The server builds it in the background (minutes on a busy host): start it, poll, then download.
  const clip = (value, size) => (value || '').slice(0, size)
  const period = {1: 'day', 7: 'week', 30: 'month'}[days]
  const started = await call('/ops-reports', {body: {source, period, header: {
    company: clip(profile.company_name, 60), department: clip(profile.department, 45), role: clip(profile.author_title, 40),
    author: clip(profile.author_name, 35), recipient: clip(profile.report_recipient, 50)}}})
  for (let i = 0; ; i++) {
    if (i >= 300) throw new Error('보고서가 15분 안에 끝나지 않았습니다. 잠시 후 다시 시도해 주세요.')
    await new Promise(resolve => setTimeout(resolve, 3000))
    const job = await call(`/ops-reports/${started.id}`)
    if (job.status === 'failed') throw new Error(job.error || 'PDF를 만들지 못했습니다.')
    if (job.status === 'done') break
    onProgress?.(job.elapsed)
  }
  const response = await fetch(`${API_ROOT}/console/ops-reports/${started.id}/pdf`, {credentials: 'same-origin', cache: 'no-store'})
  if (!response.ok) throw new Error(`PDF를 내려받지 못했습니다 (${response.status})`)
  const url = URL.createObjectURL(await response.blob())
  const link = Object.assign(document.createElement('a'), {href: url, download: `qless-ops-${period}-${source}.pdf`})
  document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export function ReportPage({me}) {
  const action = useAction()
  const [days, setDays] = useState(7), [report, setReport] = useState(null), [plan, setPlan] = useState(''), [opsSource, setOpsSource] = useState(me?.qless_preset ? 'local' : 'example'), [pdfWait, setPdfWait] = useState(0)
  useEffect(() => { action.run('load', () => call(`/report?days=${days}`)).then(r => r && setReport(r)) }, [days])
  const summary = useMemo(() => report && summarize(report), [report])
  if (!report) return <section className="routing-analysis-card"><Feedback action={action}/><p className="console-muted">보고서를 만드는 중입니다…</p></section>
  const p = report.profile
  const missing = !p.company_name || !p.author_name || !p.author_title
  return <>
    <section className="routing-analysis-card console-no-print">
      <div className="console-heading"><div><h3>운영 보고서</h3><p>회의·성과 보고용 문서입니다. 회사명·작성자·결재선은 ‘회사·보고서 정보’에서 바꿉니다.</p></div>
        <div className="console-actions">
          <div className="console-segment">{[[1, '일간'], [7, '주간'], [30, '월간']].map(([value, label]) => <button key={value} type="button" aria-pressed={days === value} onClick={() => setDays(value)}>{label}</button>)}</div>
          <button className="console-primary" onClick={() => window.print()}><Printer size={15}/>인쇄·PDF 저장</button>
        </div></div>
      {missing && <p className="console-error">회사명·작성자·직책이 비어 있습니다. <button type="button" className="console-link" onClick={() => go('settings')}>회사·보고서 정보 입력</button></p>}
      <div className="console-ops-pdf">
        <div><strong>운영 DB 상세 보고서 (PDF)</strong><small>QLess 운영 기록과 서버 로그로 만든 장애·성능 분석 보고서입니다. 머리글에는 위 회사·작성자 정보가 들어갑니다.</small></div>
        <div className="console-actions">
          <label>데이터<select value={opsSource} onChange={e => setOpsSource(e.target.value)}>{me?.qless_preset && <option value="local">운영 기록</option>}<option value="example">예시 데이터</option></select></label>
          <button type="button" className="console-secondary" disabled={Boolean(action.busy)} onClick={() => { setPdfWait(0); action.run('pdf', () => downloadOpsPdf(p, days, opsSource, setPdfWait), 'PDF를 내려받았습니다.') }}>{action.busy === 'pdf' ? `PDF 만드는 중… ${pdfWait ? `${pdfWait}초` : ''}` : 'PDF 내려받기'}</button>
          {action.busy === 'pdf' && <small className="console-muted">운영 기록이 많으면 몇 분 걸립니다. 이 화면을 열어 두세요.</small>}
        </div>
      </div>
      <Feedback action={action}/>
      <label>조치 및 향후 계획 (보고서 5항에 들어갑니다)<textarea rows="3" value={plan} onChange={e => setPlan(e.target.value)} placeholder="예: ai1 메모리 설정 조정, 다음 주 GPU 서버 1대 증설 검토"/></label>
    </section>
    <article className="console-document" aria-label="운영 보고서 미리보기">
      <header>
        <div className="console-doc-brand">{p.logo_data_url && <img src={p.logo_data_url} alt=""/>}<div><strong>{p.company_name || '회사명 미입력'}</strong>{p.company_name_en && <small>{p.company_name_en}</small>}</div></div>
        <div className="console-doc-meta"><span className="console-doc-class">{p.classification}</span><small>문서번호 {report.document_number}</small></div>
      </header>
      <h1>AI 서버 운영 {days === 1 ? '일간' : days === 7 ? '주간' : '월간'} 보고서</h1>
      <div className="console-doc-top">
        <table className="console-doc-info"><tbody>
          <tr><th>보고일</th><td>{date(report.generated_at)}</td></tr>
          <tr><th>보고 기간</th><td>{date(report.period.start)} ~ {date(report.period.end)}</td></tr>
          <tr><th>작성 부서</th><td>{p.department || '—'}</td></tr>
          <tr><th>작성자</th><td>{p.author_name || '—'} {p.author_title}</td></tr>
          <tr><th>수신</th><td>{p.report_recipient || '—'}</td></tr>
          <tr><th>연락처</th><td>{[p.author_email, p.author_phone].filter(Boolean).join(' · ') || '—'}</td></tr>
        </tbody></table>
        {p.approval_line.length > 0 && <table className="console-doc-approval" aria-label="결재란"><tbody>
          <tr><th rowSpan="3" scope="row">결<br/>재</th>{p.approval_line.map((a, i) => <td key={i} className="role">{a.role}</td>)}</tr>
          <tr>{p.approval_line.map((a, i) => <td key={i} className="sign"/>)}</tr>
          <tr>{p.approval_line.map((a, i) => <td key={i} className="who">{a.name}{a.title ? <small>{a.title}</small> : null}</td>)}</tr>
        </tbody></table>}
      </div>
      <h2>1. 요약</h2>
      <ul>{summary.lines.map((line, i) => <li key={i}>{line}</li>)}</ul>
      <h2>2. 클러스터 현황</h2>
      <table className="console-doc-table"><thead><tr><th>클러스터</th><th>모델</th><th>분배 정책</th><th>로드밸런서</th><th>정상 서버</th></tr></thead>
        <tbody>{report.clusters.map(c => <tr key={c.name}><td>{c.name}</td><td>{c.model}</td><td>{c.policy_label}</td><td>{c.lb || '—'}</td><td>{c.healthy_workers}/{c.workers}대</td></tr>)}</tbody></table>
      <h2>3. 서버별 성능 변화</h2>
      <table className="console-doc-table"><thead><tr><th>서버</th><th>GPU</th><th>요청 (직전→이번)</th><th>95% 응답 시간 (직전→이번)</th><th>95% 대기 시간</th><th>실패</th></tr></thead>
        <tbody>{summary.servers.map(s => <tr key={`${s.cluster}-${s.server}`}><td>{s.cluster} · {s.server}</td><td>{s.gpu || '—'}</td>
          <td>{number(s.previous.requests)} → {number(s.current.requests)}</td><td>{ms(s.previous.p95_ms)} → {ms(s.current.p95_ms)}</td><td>{ms(s.current.queue_p95_ms)}</td><td>{number(s.current.failed)}</td></tr>)}</tbody></table>
      <h2>4. 장애·이상 발생 현황</h2>
      {summary.incidents.length ? <table className="console-doc-table"><thead><tr><th>발생 시각</th><th>구분</th><th>대상</th><th>내용</th><th>지속</th><th>상태</th></tr></thead>
        <tbody>{summary.incidents.map(i => <tr key={i.id}><td>{when(i.created_at)}</td><td>{SEVERITY[i.severity]?.[0]}</td><td>{i.cluster}{i.server_name ? ` · ${i.server_name}` : ''}</td><td>{i.title}</td><td>{duration(i.duration_seconds)}</td><td>{ALERT_STATUS[i.status]}</td></tr>)}</tbody></table>
        : <p>보고 기간 중 기준을 넘은 장애·이상이 없습니다.</p>}
      <h2>5. 조치 및 향후 계획</h2>
      <p className="console-doc-plan">{plan || '작성된 계획이 없습니다.'}</p>
      <footer><span>{p.footer_note || `${p.company_name || ''} · 본 문서는 QLess 콘솔의 운영 기록으로 자동 작성되었습니다.`}</span><span>{p.classification}</span></footer>
    </article>
  </>
}

// ---------- settings ----------

export function SettingsPage(props) {
  return <>
    <ProfileSettings {...props}/>
    {props.me.user.role === 'owner' && <MailSettings me={props.me}/>}
  </>
}

function ProfileSettings({me, refresh}) {
  const action = useAction()
  const [profile, setProfile] = useState(null)
  useEffect(() => { call('/profile').then(setProfile).catch(e => action.setError(e.message)) }, [])
  if (!profile) return <section className="routing-analysis-card"><Feedback action={action}/><p className="console-muted">불러오는 중…</p></section>
  const set = key => event => setProfile({...profile, [key]: event.target.value})
  const field = (key, label, props = {}) => <label>{label}<input value={profile[key]} onChange={set(key)} {...props}/></label>
  const approvals = profile.approval_line
  const setApproval = (index, key, value) => setProfile({...profile, approval_line: approvals.map((a, i) => i === index ? {...a, [key]: value} : a)})
  async function logo(event) {
    const file = event.target.files?.[0]
    if (!file) return
    if (file.size > 200_000) { action.setError('로고는 200KB 이하 이미지로 올려 주세요.'); return }
    const reader = new FileReader()
    reader.onload = () => setProfile(previous => ({...previous, logo_data_url: reader.result}))
    reader.readAsDataURL(file)
  }
  return <section className="routing-analysis-card">
    <h3>회사·보고서 정보</h3>
    <p>운영 보고서 머리글·작성자·결재란에 들어갑니다. 실제 회사 문서처럼 표시할 정보를 입력해 주세요.</p>
    <form className="console-form" onSubmit={async event => {event.preventDefault(); if (await action.run('save', () => call('/profile', {method: 'PUT', body: profile}), '저장했습니다. 운영 보고서에 바로 반영됩니다.')) refresh()}}>
      <fieldset className="console-fieldset"><legend>회사</legend>
        <div className="console-row">{field('company_name', '회사명', {maxLength: 80, required: true})}{field('company_name_en', '영문 회사명', {maxLength: 80})}{field('department', '작성 부서', {maxLength: 60, placeholder: '예: 인프라운영팀'})}</div>
        <div className="console-row console-logo">
          <label>회사 로고 (200KB 이하)<input type="file" accept="image/png,image/jpeg,image/svg+xml,image/webp" onChange={logo}/></label>
          {profile.logo_data_url && <><img src={profile.logo_data_url} alt="등록된 로고"/><button type="button" className="console-ghost" onClick={() => setProfile({...profile, logo_data_url: ''})}>로고 삭제</button></>}
        </div>
      </fieldset>
      <fieldset className="console-fieldset"><legend>작성자</legend>
        <div className="console-row">{field('author_name', '이름', {maxLength: 40, required: true})}{field('author_title', '직책', {maxLength: 40, required: true, placeholder: '예: 선임 매니저'})}</div>
        <div className="console-row">{field('author_email', '이메일', {type: 'email', maxLength: 120})}{field('author_phone', '연락처', {maxLength: 30, placeholder: '02-000-0000'})}</div>
      </fieldset>
      <fieldset className="console-fieldset"><legend>문서 서식</legend>
        <div className="console-row">
          {field('report_recipient', '수신', {maxLength: 80, placeholder: '예: 인프라본부장'})}
          {field('document_prefix', '문서번호 접두어', {maxLength: 20})}
          <label>보안 등급<select value={profile.classification} onChange={set('classification')}>{['공개', '사내 한정', '대외비', '기밀'].map(x => <option key={x}>{x}</option>)}</select></label>
        </div>
        {field('footer_note', '하단 문구', {maxLength: 200, placeholder: '예: 본 문서는 사내 한정 자료로 외부 반출을 금합니다.'})}
      </fieldset>
      <fieldset className="console-fieldset"><legend>결재선 (최대 5단계)</legend>
        {approvals.map((a, i) => <div className="console-row" key={i}>
          <label>단계<input value={a.role} maxLength={20} required onChange={e => setApproval(i, 'role', e.target.value)} placeholder="담당·검토·승인"/></label>
          <label>이름<input value={a.name} maxLength={30} onChange={e => setApproval(i, 'name', e.target.value)}/></label>
          <label>직책<input value={a.title} maxLength={30} onChange={e => setApproval(i, 'title', e.target.value)}/></label>
          <button type="button" className="console-ghost" aria-label={`${i + 1}단계 삭제`} onClick={() => setProfile({...profile, approval_line: approvals.filter((_, j) => j !== i)})}><Trash2 size={15}/></button>
        </div>)}
        {approvals.length < 5 && <button type="button" className="console-secondary" onClick={() => setProfile({...profile, approval_line: [...approvals, {role: ['담당', '검토', '승인', '전결', '참조'][approvals.length], name: approvals.length ? '' : profile.author_name, title: approvals.length ? '' : profile.author_title}]})}><Plus size={15}/>결재 단계 추가</button>}
      </fieldset>
      <div className="console-actions"><button className="console-primary" disabled={Boolean(action.busy)}>{action.busy ? '저장 중…' : '저장'}</button><button type="button" className="console-secondary" onClick={() => go('report')}>보고서 미리보기</button></div>
      <Feedback action={action}/>
    </form>
    <p className="console-muted">계정: {me.user.email} · 역할 {me.user.role === 'owner' ? '소유자' : me.user.role}</p>
  </section>
}

function MailSettings({me}) {
  const action = useAction()
  const [mail, setMail] = useState(null), [to, setTo] = useState(me.user.email)
  useEffect(() => { call('/mail').then(setMail).catch(e => action.setError(e.message)) }, [])
  const TLS = {starttls: 'STARTTLS', ssl: 'SSL/TLS', none: '암호화 없음'}
  return <section className="routing-analysis-card">
    <h3>메일 발송 (SMTP)</h3>
    <p>팀 초대 링크와 메일 알림 채널이 이 설정으로 발송됩니다. 계정과 비밀번호는 서버의 console.env에만 두고 화면에는 표시하지 않습니다.</p>
    {mail && (mail.configured
      ? <dl className="console-roles">
          <div><dt>발송 서버</dt><dd>{mail.host}:{mail.port} · {TLS[mail.tls] || mail.tls}{mail.auth ? ' · 로그인 사용' : ''}</dd></div>
          <div><dt>보내는 사람</dt><dd>{mail.from_name} &lt;{mail.sender}&gt;</dd></div>
        </dl>
      : <p className="console-notice">아직 메일 보내기가 설정되지 않았습니다. 서버 관리자에게 메일 계정 설정을 요청해 주세요(설정 파일 console.env의 AICAP_SMTP_ 값). 그 전까지 초대는 복사한 링크를 직접 전달하면 됩니다.</p>)}
    {mail?.configured && <form className="console-form" onSubmit={event => { event.preventDefault(); action.run('test', () => call('/mail/test', {body: {to}}), `${to}로 테스트 메일을 보냈습니다. 받은편지함(스팸함 포함)을 확인해 주세요.`) }}>
      <div className="console-row">
        <label className="grow">받는 주소<input type="email" required maxLength={120} value={to} onChange={e => setTo(e.target.value)}/></label>
      </div>
      <div className="console-actions"><button className="console-primary" disabled={Boolean(action.busy)}><Send size={15}/>{action.busy ? '보내는 중…' : '테스트 메일 보내기'}</button></div>
    </form>}
    <Feedback action={action}/>
  </section>
}
