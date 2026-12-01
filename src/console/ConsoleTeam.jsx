import React, {useEffect, useState} from 'react'
import {API_ROOT} from '../apiRoot.js'
import {Copy, KeyRound, Plus, Send, Trash2} from 'lucide-react'
import {call, date, number, when} from './api.js'

const ROLE_LABEL = {owner: '소유자', admin: '관리자', operator: '운영자', viewer: '열람자'}
const ROLE_HELP = {
  admin: '클러스터·서버 관리, 실제 설치, 서버 접속 키·알림·API 키·팀원 관리',
  operator: 'AI 요청 보내기, 분배 테스트, 시연 설치, 알림 확인, 운영 도우미 문서 관리',
  viewer: '화면 보기, 운영 도우미에 질문, 보고서 보기',
}
const LEVEL = {viewer: 0, operator: 1, admin: 2, owner: 3}
export const can = (me, level) => LEVEL[me?.user?.role] >= LEVEL[level]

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

export const NeedRole = ({me, level, children}) => can(me, level) ? children :
  <section className="routing-analysis-card"><h3>권한이 필요합니다</h3>
    <p>이 화면은 {ROLE_LABEL[level]} 이상만 사용할 수 있습니다. 현재 권한: {ROLE_LABEL[me.user.role]}. 회사 관리자에게 권한 변경을 요청해 주세요.</p></section>

function CopyBox({label, value}) {
  const [copied, setCopied] = useState(false)
  return <div className="console-copy">
    <span>{label}</span>
    <code>{value}</code>
    <button type="button" className="console-ghost" onClick={async () => {
      try { await navigator.clipboard.writeText(value); setCopied(true); setTimeout(() => setCopied(false), 1500) } catch { /* clipboard blocked */ }
    }}><Copy size={14}/>{copied ? '복사됨' : '복사'}</button>
  </div>
}

// ---------- team ----------

export function TeamPage({me, refresh}) {
  const action = useAction()
  const [data, setData] = useState(null), [form, setForm] = useState({email: '', role: 'operator'}), [link, setLink] = useState(null)
  const load = () => call('/members').then(setData).catch(e => action.setError(e.message))
  useEffect(() => { load() }, [])
  const admin = can(me, 'admin')
  const inviteUrl = token => `${window.location.origin}${window.location.pathname}#console/invite/${token}`
  return <>
    <section className="routing-analysis-card">
      <div className="console-heading"><div><h3>팀원</h3><p>회사 계정 하나에 여러 사람이 권한별로 들어옵니다. 초대 링크는 {7}일 동안 한 번만 쓸 수 있습니다.</p></div></div>
      <dl className="console-roles">{Object.entries(ROLE_HELP).map(([role, help]) => <div key={role}><dt>{ROLE_LABEL[role]}</dt><dd>{help}</dd></div>)}</dl>
      {data && <div className="routing-analysis-table console-table"><table>
        <thead><tr><th scope="col">이름</th><th scope="col">이메일</th><th scope="col">직책</th><th scope="col">권한</th><th scope="col">관리</th></tr></thead>
        <tbody>{data.members.map(m => <tr key={m.id}><th scope="row">{m.name}{m.id === me.user.user_id && <small>나</small>}</th><td>{m.email}</td><td>{m.title || '—'}</td>
          <td>{admin && m.role !== 'owner' && m.id !== me.user.user_id ? <select aria-label={`${m.name} 권한`} value={m.role} onChange={async e => {
            await action.run('role', () => call(`/members/${m.id}`, {method: 'PATCH', body: {role: e.target.value}}), `${m.name}의 권한을 바꿨습니다.`); load()
          }}>{Object.entries(ROLE_LABEL).filter(([r]) => LEVEL[r] <= LEVEL[me.user.role]).map(([r, label]) => <option key={r} value={r}>{label}</option>)}</select> : ROLE_LABEL[m.role]}</td>
          <td className="console-row-actions">{m.id === me.user.user_id ? <small>본인 계정</small> : m.role === 'owner' ? <small>소유자는 변경 불가</small> : !admin ? <small>—</small> : null}{admin && m.role !== 'owner' && m.id !== me.user.user_id &&
            <button type="button" className="danger" onClick={async () => {
              if (!window.confirm(`${m.name}(${m.email})을(를) 팀에서 내보낼까요? 바로 로그아웃됩니다.`)) return
              await action.run('remove', () => call(`/members/${m.id}`, {method: 'DELETE'}), '팀에서 내보냈습니다.'); load()
            }}>내보내기</button>}</td></tr>)}</tbody>
      </table></div>}
      <Feedback action={action}/>
    </section>
    {admin && <section className="routing-analysis-card">
      <h3>팀원 초대</h3>
      <p>초대 링크를 만들고{me.email_available ? ' 받는 사람에게 메일로 보냅니다' : ' 직접 전달합니다'}. 받은 사람은 링크에서 바로 가입하거나, 이미 계정이 있으면 로그인 후 수락합니다.</p>
      <form className="console-form" onSubmit={async event => {
        event.preventDefault()
        const result = await action.run('invite', () => call('/invites', {body: form}))
        if (result) {
          const mail = result.email?.status
          if (mail === 'sent') action.setNotice(`${form.email}에게 초대 메일을 보냈습니다. 아래 링크를 직접 전달해도 됩니다.`)
          else if (mail === 'failed') action.setError(`초대 링크는 만들었지만 메일 발송에 실패했습니다: ${result.email.detail} 아래 링크를 직접 전달해 주세요.`)
          else action.setNotice(`${form.email}에게 보낼 초대 링크를 만들었습니다. 메일 발송이 설정되지 않아 링크를 직접 전달해 주세요.`)
          setLink({email: form.email, url: inviteUrl(result.token)}); setForm({email: '', role: form.role}); load()
        }
      }}>
        <div className="console-row">
          <label className="grow">이메일<input type="email" required maxLength={120} value={form.email} onChange={e => setForm({...form, email: e.target.value})}/></label>
          <label>권한<select value={form.role} onChange={e => setForm({...form, role: e.target.value})}>
            {['admin', 'operator', 'viewer'].filter(r => LEVEL[r] <= LEVEL[me.user.role]).map(r => <option key={r} value={r}>{ROLE_LABEL[r]}</option>)}</select></label>
        </div>
        <div className="console-actions"><button className="console-primary" disabled={Boolean(action.busy)}><Plus size={15}/>{me.email_available ? '초대 메일 보내기' : '초대 링크 만들기'}</button></div>
      </form>
      {link && <CopyBox label={`${link.email} 초대 링크 (이 화면을 벗어나면 다시 볼 수 없습니다)`} value={link.url}/>}
      {data?.invites?.length > 0 && <div className="routing-analysis-table console-table"><table>
        <thead><tr><th scope="col">대기 중인 초대</th><th scope="col">권한</th><th scope="col">만료</th><th scope="col">관리</th></tr></thead>
        <tbody>{data.invites.map(i => <tr key={i.id}><th scope="row">{i.email}</th><td>{ROLE_LABEL[i.role]}</td><td>{date(i.expires_at)}</td>
          <td className="console-row-actions"><button type="button" className="danger" onClick={async () => { await action.run('revoke', () => call(`/invites/${i.id}`, {method: 'DELETE'}), '초대를 취소했습니다.'); load() }}>취소</button></td></tr>)}</tbody>
      </table></div>}
    </section>}
  </>
}

// ---------- invite accept (works signed out) ----------

export function InvitePage({token, signedIn, onDone}) {
  const action = useAction()
  const [info, setInfo] = useState(null), [form, setForm] = useState({name: '', password: '', title: ''})
  useEffect(() => { action.run('load', () => call(`/invites/preview/${token}`)).then(r => r && setInfo(r)) }, [token])
  async function accept(event) {
    event.preventDefault()
    const done = await action.run('accept', () => call('/invites/accept', {body: {token, ...form}}))
    if (done) { window.location.hash = '#console/overview'; onDone() }
  }
  return <section className="routing-analysis-card console-auth">
    <div className="console-auth-intro">
      <span className="routing-analysis-kicker">QLess 팀 초대</span>
      {info ? <><h2>{info.workspace}에서<br/>{info.role_label}(으)로 초대했습니다</h2><p>초대받은 이메일: {info.email}</p></> : <h2>초대 확인 중</h2>}
    </div>
    <form className="console-form console-auth-form" onSubmit={accept}>
      <Feedback action={action}/>
      {info && !info.has_account && <>
        <label>이름<input required maxLength={40} value={form.name} onChange={e => setForm({...form, name: e.target.value})} autoComplete="name"/></label>
        <label>직책<input maxLength={40} value={form.title} onChange={e => setForm({...form, title: e.target.value})} placeholder="예: 운영 담당"/></label>
        <label>비밀번호<input type="password" required minLength={8} maxLength={128} value={form.password} autoComplete="new-password" onChange={e => setForm({...form, password: e.target.value})}/></label>
        <button className="console-primary" disabled={Boolean(action.busy)}>가입하고 합류하기</button>
      </>}
      {info?.has_account && (signedIn
        ? <button className="console-primary" disabled={Boolean(action.busy)}>초대 수락</button>
        : <p className="console-notice">이미 계정이 있는 이메일입니다. 먼저 {info.email}로 로그인한 뒤 이 링크를 다시 열어 주세요.
          <button type="button" className="console-link" onClick={() => { window.location.hash = '#console/overview' }}>로그인하러 가기</button></p>)}
    </form>
  </section>
}

// ---------- integrations: SSH keys + notification channels ----------

const KIND_FIELDS = {
  slack: [['url', '슬랙 웹훅 주소 (슬랙 앱 설정에서 복사)', 'https://hooks.slack.com/services/…']],
  discord: [['url', '웹훅 URL', 'https://discord.com/api/webhooks/…']],
  webhook: [['url', '알림을 받을 주소 (웹훅)', 'https://example.com/qless-alerts']],
  email: [['to', '받는 메일', 'ops@company.com']],
  sms: [['to', '받는 전화번호', '010-1234-5678'], ['url', '문자 발송 업체가 알려 준 주소 (웹훅)', 'https://sms-provider.example/send']],
}
const SEVERITY_LABEL = {info: '모든 알림', warning: '주의 이상', critical: '긴급만'}

export function IntegrationsPage({me}) {
  const action = useAction()
  const [keys, setKeys] = useState([]), [newKey, setNewKey] = useState(null), [keyForm, setKeyForm] = useState({name: '', private_key: '', upload: false})
  const [channels, setChannels] = useState(null), [form, setForm] = useState({kind: 'slack', name: '', url: '', to: '', min_severity: 'warning'}), [log, setLog] = useState(null)
  const loadKeys = () => call('/ssh-keys').then(setKeys).catch(() => {})
  const loadChannels = () => call('/channels').then(setChannels).catch(e => action.setError(e.message))
  useEffect(() => { loadKeys(); loadChannels() }, [])
  if (!can(me, 'admin')) return <NeedRole me={me} level="admin"/>
  return <>
    <section className="routing-analysis-card">
      <h3>서버 접속 키 (SSH 키)</h3>
      <p>콘솔이 키를 만들면 공개키만 서버의 <code>~/.ssh/authorized_keys</code>에 추가하면 됩니다. 개인키는 암호화해 저장하고 화면에 다시 보여 주지 않습니다. 서버마다 ‘클러스터·서버 → 수정’에서 키를 지정합니다.</p>
      {!me.ssh_enabled && <p className="console-error">지금 이 콘솔은 실제 서버 접속이 꺼져 있어, 키를 등록해도 설치는 화면 시연으로만 진행됩니다.</p>}
      <form className="console-form" onSubmit={async event => {
        event.preventDefault()
        const result = await action.run('key', () => call('/ssh-keys', {body: {name: keyForm.name, private_key: keyForm.upload ? keyForm.private_key : undefined}}),
          keyForm.upload ? '개인키를 등록했습니다.' : '새 키를 만들었습니다. 아래 명령을 서버에서 한 번 실행해 주세요.')
        if (result) { setNewKey(result); setKeyForm({name: '', private_key: '', upload: false}); loadKeys() }
      }}>
        <div className="console-row">
          <label className="grow">키 이름<input required maxLength={40} value={keyForm.name} onChange={e => setKeyForm({...keyForm, name: e.target.value})} placeholder="예: 운영 서버 배포 키"/></label>
          <label className="console-check"><input type="checkbox" checked={keyForm.upload} onChange={e => setKeyForm({...keyForm, upload: e.target.checked})}/>가지고 있는 개인키 올리기</label>
        </div>
        {keyForm.upload && <label>개인키 파일 내용 (암호가 걸리지 않은 키)<textarea rows="5" value={keyForm.private_key} onChange={e => setKeyForm({...keyForm, private_key: e.target.value})} placeholder="-----BEGIN OPENSSH PRIVATE KEY-----" spellCheck="false"/></label>}
        <div className="console-actions"><button className="console-primary" disabled={Boolean(action.busy)}><KeyRound size={15}/>{keyForm.upload ? '키 등록' : '새 키 만들기'}</button></div>
      </form>
      {newKey && <>
        <CopyBox label={`서버에 접속해 이 명령을 한 번 실행하세요 · 키 확인값 ${newKey.fingerprint}`} value={newKey.install}/>
      </>}
      {keys.length > 0 && <div className="routing-analysis-table console-table"><table>
        <thead><tr><th scope="col">키</th><th scope="col">키 확인값</th><th scope="col">사용 서버</th><th scope="col">관리</th></tr></thead>
        <tbody>{keys.map(k => <tr key={k.id}><th scope="row">{k.name}<small>{date(k.created_at)}</small></th><td><code>{k.fingerprint}</code></td><td>{k.servers}대</td>
          <td className="console-row-actions">
            <button type="button" onClick={() => navigator.clipboard?.writeText(k.public_key)}>공개키 복사</button>
            <button type="button" className="danger" onClick={async () => {
              if (!window.confirm(`'${k.name}' 키를 삭제할까요? 이 키를 쓰는 서버 ${k.servers}대는 실제 설치를 할 수 없게 됩니다. 서버의 authorized_keys에서도 지워 주세요.`)) return
              await action.run('delkey', () => call(`/ssh-keys/${k.id}`, {method: 'DELETE'}), '키를 삭제했습니다.'); loadKeys()
            }}>삭제</button></td></tr>)}</tbody>
      </table></div>}
    </section>
    <section className="routing-analysis-card">
      <h3>외부 알림 채널</h3>
      <p>콘솔 화면 알림과 함께 슬랙·디스코드·메일·문자 등으로도 받을 수 있습니다. 입력한 주소는 암호화해 저장하고 일부만 보여 줍니다.</p>
      <form className="console-form" onSubmit={async event => {
        event.preventDefault()
        const result = await action.run('channel', () => call('/channels', {body: form}), '채널을 추가했습니다. 테스트 발송으로 확인해 보세요.')
        if (result) { setForm({...form, name: '', url: '', to: ''}); loadChannels() }
      }}>
        <div className="console-row">
          <label>종류<select value={form.kind} onChange={e => setForm({...form, kind: e.target.value})}>
            {Object.entries(channels?.kinds || {slack: '슬랙'}).map(([k, label]) => <option key={k} value={k} disabled={k === 'email' && !channels?.email_available}>{label}{k === 'email' && !channels?.email_available ? ' (SMTP 미설정)' : ''}</option>)}</select></label>
          <label>이름<input required maxLength={40} value={form.name} onChange={e => setForm({...form, name: e.target.value})} placeholder="예: 인프라팀 채널"/></label>
          <label>보낼 알림<select value={form.min_severity} onChange={e => setForm({...form, min_severity: e.target.value})}>
            {Object.entries(SEVERITY_LABEL).map(([k, label]) => <option key={k} value={k}>{label}</option>)}</select></label>
        </div>
        <div className="console-row">{KIND_FIELDS[form.kind].map(([key, label, placeholder]) =>
          <label key={key} className="grow">{label}<input required maxLength={key === 'url' ? 500 : 120} value={form[key]} placeholder={placeholder} onChange={e => setForm({...form, [key]: e.target.value})}/></label>)}</div>
        {form.kind === 'sms' && <small className="console-muted">문자는 사용 중인 발송 업체의 웹훅으로 {'{"to": 번호, "text": 내용}'}을 보냅니다.</small>}
        <div className="console-actions"><button className="console-primary" disabled={Boolean(action.busy)}><Plus size={15}/>채널 추가</button></div>
      </form>
      <Feedback action={action}/>
      {channels?.channels?.length > 0 && <div className="routing-analysis-table console-table"><table>
        <thead><tr><th scope="col">채널</th><th scope="col">대상</th><th scope="col">보낼 알림</th><th scope="col">최근 발송</th><th scope="col">관리</th></tr></thead>
        <tbody>{channels.channels.map(ch => <tr key={ch.id}><th scope="row">{ch.name}<small>{channels.kinds[ch.kind]}{ch.enabled ? '' : ' · 꺼짐'}</small></th><td>{ch.target_hint}</td>
          <td>{SEVERITY_LABEL[ch.min_severity]}</td>
          <td>{ch.last_delivery ? <>{ch.last_delivery.status === 'sent' ? '성공' : '실패'}<small>{when(ch.last_delivery.at)} · {ch.last_delivery.detail}</small></> : '—'}</td>
          <td className="console-row-actions">
            <button type="button" onClick={() => action.run('test', () => call(`/channels/${ch.id}/test`, {method: 'POST'}), `${ch.name}로 테스트 알림을 보냈습니다.`).then(loadChannels)}><Send size={13}/>테스트</button>
            <button type="button" onClick={async () => { await action.run('toggle', () => call(`/channels/${ch.id}`, {method: 'PATCH', body: {enabled: !ch.enabled}})); loadChannels() }}>{ch.enabled ? '끄기' : '켜기'}</button>
            <button type="button" onClick={async () => setLog({channel: ch, rows: await call(`/channels/${ch.id}/deliveries`)})}>기록</button>
            <button type="button" className="danger" onClick={async () => { if (window.confirm(`'${ch.name}' 채널을 삭제할까요?`)) { await action.run('del', () => call(`/channels/${ch.id}`, {method: 'DELETE'})); loadChannels() } }}>삭제</button>
          </td></tr>)}</tbody>
      </table></div>}
      {log && <div className="console-deliveries"><strong>{log.channel.name} 발송 기록</strong>
        {log.rows.length ? <ul>{log.rows.map((d, i) => <li key={i}>{when(d.at)} · {d.status === 'sent' ? '성공' : '실패'} · {d.title || '테스트'} · {d.detail}</li>)}</ul> : <p className="console-muted">발송 기록이 없습니다.</p>}</div>}
    </section>
  </>
}

// ---------- API keys ----------

export function ApiKeysPage({me, clusters}) {
  const action = useAction()
  const [keys, setKeys] = useState([]), [created, setCreated] = useState(null)
  const [form, setForm] = useState({name: '', cluster_id: clusters[0]?.id || '', rpm_limit: 60, monthly_limit: 10000})
  const load = () => call('/api-keys').then(setKeys).catch(e => action.setError(e.message))
  useEffect(() => { if (can(me, 'admin')) load() }, [])
  if (!can(me, 'admin')) return <NeedRole me={me} level="admin"/>
  const base = `${window.location.origin}${API_ROOT}/gateway/v1`
  const sample = created ? `curl ${base}/chat/completions \\\n  -H "Authorization: Bearer ${created.key}" \\\n  -H "Content-Type: application/json" \\\n  -d '{"messages":[{"role":"user","content":"안녕하세요"}]}'` : ''
  return <>
    <section className="routing-analysis-card">
      <h3>API 키</h3>
      <p>우리 서비스(앱·웹사이트)가 이 클러스터의 AI 모델을 쓸 때 넣는 비밀 키입니다. OpenAI API와 같은 방식으로 호출합니다. 키마다 연결할 클러스터와 분당·월간 한도를 정합니다. 키 원문은 만들 때 한 번만 보여 줍니다.</p>
      <form className="console-form" onSubmit={async event => {
        event.preventDefault()
        const result = await action.run('create', () => call('/api-keys', {body: {...form, cluster_id: Number(form.cluster_id)}}), '키를 만들었습니다. 지금 복사해 두세요.')
        if (result) { setCreated(result); setForm({...form, name: ''}); load() }
      }}>
        <div className="console-row">
          <label>키 이름<input required maxLength={40} value={form.name} onChange={e => setForm({...form, name: e.target.value})} placeholder="예: 고객센터 챗봇"/></label>
          <label>연결 클러스터<select required value={form.cluster_id} onChange={e => setForm({...form, cluster_id: e.target.value})}>
            {clusters.map(c => <option key={c.id} value={c.id}>{c.name}</option>)}</select></label>
          <label>분당 한도<input type="number" min="1" max="6000" value={form.rpm_limit} onChange={e => setForm({...form, rpm_limit: Number(e.target.value)})}/></label>
          <label>월간 한도<input type="number" min="1" max="10000000" value={form.monthly_limit} onChange={e => setForm({...form, monthly_limit: Number(e.target.value)})}/></label>
        </div>
        <div className="console-actions"><button className="console-primary" disabled={Boolean(action.busy) || !clusters.length}><KeyRound size={15}/>키 만들기</button></div>
      </form>
      <Feedback action={action}/>
      {created && <><CopyBox label="API 키 (이 화면을 벗어나면 다시 볼 수 없으니 지금 복사해 두세요)" value={created.key}/><CopyBox label="호출 예시" value={sample}/></>}
    </section>
    {keys.length > 0 && <section className="routing-analysis-card"><h3>발급한 키와 사용량</h3>
      <div className="routing-analysis-table console-table"><table>
        <thead><tr><th scope="col">키</th><th scope="col">클러스터</th><th scope="col">이번 달 사용</th><th scope="col">최근 14일</th><th scope="col">마지막 사용</th><th scope="col">관리</th></tr></thead>
        <tbody>{keys.map(k => { const top = Math.max(1, ...k.daily.map(d => d.requests)); return <tr key={k.id} className={k.revoked_at ? 'revoked' : ''}>
          <th scope="row">{k.name}<small><code>{k.prefix}…</code>{k.revoked_at ? ' · 폐기됨' : ''}</small></th><td>{k.cluster_name || '삭제된 클러스터'}</td>
          <td>{number(k.month_requests)} / {number(k.monthly_limit)}건<small>분당 {number(k.rpm_limit)}건 · 출력 {number(k.month_tokens)}토큰</small>
            <i className="analysis-track"><i style={{width: `${Math.min(100, k.month_requests / k.monthly_limit * 100)}%`}}/></i></td>
          <td><span className="console-spark" aria-label={k.daily.map(d => `${d.day} ${d.requests}건`).join(', ') || '사용 없음'}>{k.daily.map(d => <i key={d.day} title={`${d.day} ${d.requests}건`} style={{height: `${Math.max(8, d.requests / top * 100)}%`}}/>)}</span></td>
          <td>{when(k.last_used_at)}</td>
          <td className="console-row-actions">{!k.revoked_at && <button type="button" className="danger" onClick={async () => {
            if (!window.confirm(`'${k.name}' 키를 폐기할까요? 이 키를 쓰는 서비스는 즉시 401 오류를 받습니다.`)) return
            await action.run('revoke', () => call(`/api-keys/${k.id}`, {method: 'DELETE'}), '키를 폐기했습니다.'); load()
          }}>폐기</button>}</td></tr> })}</tbody>
      </table></div></section>}
  </>
}
