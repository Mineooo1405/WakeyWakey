/** Windows toast for the person at the laptop; this never touches an agent session. */
import { spawn as nodeSpawn } from 'node:child_process'

// Windows PowerShell's registered AppUserModelID. A toast sent with this id is
// shown by the Windows notification platform without installing an extra app.
export const POWERSHELL_TOAST_APP_ID = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'

function xmlEscape(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&apos;',
  }[ch]))
}

export function toastXml({ title = 'WakeyWakey health', body = '' } = {}) {
  return '<toast><visual><binding template="ToastGeneric">'
    + `<text>${xmlEscape(title)}</text><text>${xmlEscape(body)}</text>`
    + '</binding></visual></toast>'
}

export function toastScript(note) {
  const xml = Buffer.from(toastXml(note), 'utf8').toString('base64')
  return [
    "$ErrorActionPreference = 'Stop'",
    '[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null',
    '[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null',
    `$xmlText = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('${xml}'))`,
    '$xml = New-Object Windows.Data.Xml.Dom.XmlDocument',
    '$xml.LoadXml($xmlText)',
    '$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)',
    `[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('${POWERSHELL_TOAST_APP_ID}').Show($toast)`,
  ].join('\n')
}

/** Show a local Windows toast. Other platforms (and missing spawn support) are a no-op. */
export function showWindowsToast(note, { platform = process.platform, spawn = nodeSpawn } = {}) {
  if (platform !== 'win32') return false
  try {
    const encoded = Buffer.from(toastScript(note), 'utf16le').toString('base64')
    const child = spawn('powershell.exe', [
      '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-EncodedCommand', encoded,
    ], { stdio: 'ignore', windowsHide: true })
    child?.on?.('error', () => {})
    child?.unref?.()
    return true
  } catch {
    return false
  }
}
