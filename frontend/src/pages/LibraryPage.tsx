import { ReadingStudio } from '../components/ReadingStudio';
import type { VidNoteApi, JobItem, ReadingSize } from '../lib/types';

interface LibraryPageProps {
  api: VidNoteApi;
  jobs: JobItem[];
  jobsState: 'loading' | 'ready' | 'error';
  query: string;
  readingSize: ReadingSize;
  onQueryChange: (q: string) => void;
  onCycleReadingSize: () => void;
  onNotify: (message: string, kind?: 'success' | 'error' | 'info') => void;
}

export function LibraryPage({
  api,
  jobs,
  jobsState,
  query,
  readingSize,
  onQueryChange,
  onCycleReadingSize,
  onNotify,
}: LibraryPageProps) {
  return (
    <ReadingStudio
      mode="library"
      api={api}
      jobs={jobs}
      jobsState={jobsState}
      selectedJobId={null}
      query={query}
      readingSize={readingSize}
      onQueryChange={onQueryChange}
      onCycleReadingSize={onCycleReadingSize}
      onNotify={onNotify}
    />
  );
}
