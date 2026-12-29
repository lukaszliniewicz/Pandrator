import { goto } from '$app/navigation';
import { remember, remembered } from './browser-storage';
import type { WorkNotice } from './work-watch';

const KEY = 'pandrator-work-notices';
export const NOTICE_TITLES: Record<WorkNotice['state'], string> = {
  finished: 'Finished',
  failed: 'Failed',
  waiting: 'Waits for you'
};

/** Browsers offer messages on this computer and over HTTPS only. */
const offered = () =>
  typeof Notification !== 'undefined' && globalThis.isSecureContext;

class WorkNotices {
  permission = $state<NotificationPermission | 'none'>('none');
  wanted = $state(false);
  readonly on = $derived(this.wanted && this.permission === 'granted');

  read() {
    this.permission = offered() ? Notification.permission : 'none';
    this.wanted = remembered(KEY) === 'on';
  }

  /** Only from a button: browsers refuse a page that asks by itself. */
  async turnOn() {
    if (!offered()) return;
    this.permission = await Notification.requestPermission();
    if (this.permission !== 'granted') return;
    this.wanted = true;
    remember(KEY, 'on');
  }

  turnOff() {
    this.wanted = false;
    remember(KEY, null);
  }

  tell(notice: WorkNotice) {
    // Another tab may have changed it since.
    this.read();
    if (!this.on) return;
    try {
      const message = new Notification(
        [NOTICE_TITLES[notice.state], notice.project]
          .filter(Boolean)
          .join(': '),
        {
          body: notice.text,
          icon: '/favicon-32.png',
          // Every open tab sees the end; messages with one tag show once.
          tag: notice.key
        }
      );
      message.onclick = () => {
        window.focus();
        void goto(notice.href);
        message.close();
      };
    } catch {
      // Browsers on phones have the word and do not let a page use it.
      this.permission = 'none';
    }
  }
}

export const workNotices = new WorkNotices();
