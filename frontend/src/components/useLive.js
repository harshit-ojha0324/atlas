import { useEffect, useState } from 'react';
import api from '../services/api';

const EVERY_MS = 5000;

// Re-read an endpoint while its page is open. Earlier data stays on screen if a
// read fails, with `failed` set so the page can say it may be out of date. `fetcher`
// must be stable across renders: define it outside the component.
export default function useLive(path, active, fetcher = api) {
  const [data, setData] = useState(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (!active) return;
    let current = true;
    let timer;
    const read = async () => {
      try {
        const fresh = await fetcher(path);
        if (current) {
          setData(fresh);
          setFailed(false);
        }
      } catch {
        if (current) setFailed(true);
      } finally {
        // A slow response must finish before another poll starts, so an older
        // read can never overwrite fresher numbers or accumulate requests.
        if (current) timer = setTimeout(read, EVERY_MS);
      }
    };
    read();
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [path, active, fetcher]);

  return { data, failed };
}
