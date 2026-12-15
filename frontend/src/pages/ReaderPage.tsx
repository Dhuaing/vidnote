import { ReadingStudio } from '../components/ReadingStudio';
import type { VidNoteApi, JobItem, ReadingSize } from '../lib/types';

interface ReaderPageProps {
  api: VidNoteApi;
  jobId: string;
  jobs: JobItem[];
  jobsState: 'loading' | 'ready' | 'error';
  query: string;
  readingSize: ReadingSize;
  onQueryChange: (q: string) => void;
  onCycleReadingSize: () => void;
  onNotify: (message: string, kind?: 'success' | 'error' | 'info') => void;
}

export function ReaderPage({
  api,
  jobId,
  jobs,
  jobsState,
  query,
  readingSize,
  onQueryChange,
  onCycleReadingSize,
  onNotify,
}: ReaderPageProps) {
  return (
    <ReadingStudio
      mode="reader"
      api={api}
      jobs={jobs}
      jobsState={jobsState}
      selectedJobId={jobId}
      query={query}
      readingSize={readingSize}
      onQueryChange={onQueryChange}
      onCycleReadingSize={onCycleReadingSize}
      onNotify={onNotify}
    />
  );
}
