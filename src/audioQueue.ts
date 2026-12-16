// BEL Cyber Network Operations Status — queued visual/audio incident alerts.
type Alert = { monitorId: string; filename: string; kind: string; eventId: string };
export type AlertPlayback = Alert & { phase: 'started' | 'ended' | 'failed' };

export class AlertAudioQueue {
  private queue: Alert[] = [];
  private active = false;
  private announced = new Set<string>();
  private unlocked = false;
  private listeners = new Set<(playback: AlertPlayback) => void>();

  subscribe(listener: (playback: AlertPlayback) => void) {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  }

  private notify(playback: AlertPlayback) {
    for (const listener of this.listeners) listener(playback);
  }

  unlock() {
    this.unlocked = true;
    void this.playNext();
  }

  enqueue(alert: Alert) {
    const key = alert.eventId;
    if (this.announced.has(key)) return;
    this.announced.add(key);
    this.queue.push(alert);
    void this.playNext();
  }

  private async playNext() {
    if (!this.unlocked || this.active || !this.queue.length) return;
    this.active = true;
    const alert = this.queue.shift()!;
    this.notify({ ...alert, phase: 'started' });
    try {
      const audio = new Audio(`http://127.0.0.1:8000/api/audio/${encodeURIComponent(alert.filename)}`);
      audio.volume = 1;
      audio.muted = false;
      await new Promise<void>((resolve, reject) => {
        const cleanup = () => {
          audio.removeEventListener('ended', onEnded);
          audio.removeEventListener('error', onError);
        };
        const onEnded = () => {
          cleanup();
          resolve();
        };
        const onError = () => {
          cleanup();
          reject(new Error(`Unable to play alert audio: ${alert.filename}`));
        };
        audio.addEventListener('ended', onEnded, { once: true });
        audio.addEventListener('error', onError, { once: true });
        try {
          void audio.play().catch((error: unknown) => {
            cleanup();
            reject(error);
          });
        } catch (error) {
          cleanup();
          reject(error);
        }
      });
    } catch (error) {
      console.error(`Alert playback failed for ${alert.filename}.`, error);
      this.announced.delete(alert.eventId);
      this.notify({ ...alert, phase: 'failed' });
    } finally {
      this.notify({ ...alert, phase: 'ended' });
      this.active = false;
      void this.playNext();
    }
  }

  async test(filename: string, token: string) {
    this.unlock();
    const response = await fetch('http://127.0.0.1:8000/api/admin/audio-test', {
      method: 'POST', headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
      body: JSON.stringify({ filename }),
    });
    if (!response.ok) throw new Error('Unable to load this audio file');
    const blob = await response.blob();
    const objectUrl = URL.createObjectURL(blob);
    const player = new Audio(objectUrl);
    player.volume = 1;
    player.muted = false;
    const playback = new Promise<void>((resolve, reject) => {
      player.addEventListener('ended', () => resolve(), { once: true });
      player.addEventListener('error', () => reject(new Error('Unable to play this audio file')), { once: true });
    });
    try {
      await Promise.all([player.play(), playback]);
    } finally {
      player.pause();
      URL.revokeObjectURL(objectUrl);
    }
  }
}

export const alertAudio = new AlertAudioQueue();