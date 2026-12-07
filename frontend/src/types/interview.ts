import interviewPositionsConfig from "../../../shared/interview_positions.json" with { type: "json" };

/** Preset job roles (shared with backend news/trending generation). */
export const PRESET_POSITION_IDS = interviewPositionsConfig.positions.map((p) => p.id);

export const PositionLabels = Object.fromEntries(
  interviewPositionsConfig.positions.map((p) => [p.id, p.label]),
) as Record<string, string>;

export type PositionKey = (typeof interviewPositionsConfig.positions)[number]["id"];

export const JOB_POSITION_OPTIONS: { value: string; label: string }[] = [
  ...interviewPositionsConfig.positions.map((p) => ({ value: p.id, label: p.label })),
  { value: "__custom__", label: "Custom..." },
];

export enum Difficulty {
  EASY = "easy",
  MEDIUM = "medium",
  HARD = "hard",
}

export enum SessionType {
  PRACTICE = "practice",
  MOCK_INTERVIEW = "mock_interview",
  RESUME_DRILL = "resume_drill",
}

export enum QuestionType {
  OPINION = "opinion",
  TECHNICAL = "technical",
  BEHAVIORAL = "behavioral",
}

export enum CreativityLevel {
  FOCUSED = "focused",
  BALANCED = "balanced",
  CREATIVE = "creative",
}

export type CodeQuestionMode = "mixed" | "include" | "exclude";
export type ApiProvider = "openai" | "deepseek" | "gemini";

export interface Message {
  id: string;
  sender: "ai" | "user";
  content: string;
  timestamp: Date;
  score?: number;
  feedback?: string;
  strengths?: string[];
  improvements?: string[];
  keywordsCovered?: string[];
  keywordsMissed?: string[];
  evaluation_details?: EvaluationDetails;
}

export interface GenerateQuestionRequest {
  position: string;
  difficulty: Difficulty | null;
  question_type: QuestionType;
  user_id: number;
  openai_api_key: string;
  openai_model?: string;
  api_provider?: ApiProvider;
  is_last_question?: boolean;
  language?: string;
  session_id?: string;
  creativity?: CreativityLevel;
  job_description?: string;
  code_question_mode?: CodeQuestionMode;
}

export interface GenerateQuestionResponse {
  question_id: string;
  content: string;
  position: string;
  difficulty: string;
  question_type: QuestionType;
  expected_keywords: string[];
  created_at: string;
  response_id?: string; // LLM response ID for follow-up chaining
}

export interface EvaluateAnswerRequest {
  question_id: string;
  user_id: number;
  answer: string;
  session_id?: string;
  openai_api_key: string;
  openai_model?: string;
  api_provider?: ApiProvider;
  job_description?: string;
}

// Follow-up conversation types
export interface ConversationEntry {
  role: "interviewer" | "candidate";
  content: string;
}

export interface FollowUpRequest {
  original_question: string;
  conversation_history: ConversationEntry[];
  follow_up_number: number;
  max_follow_ups: number;
  position: string;
  difficulty: string | null;
  user_id: number;
  openai_api_key: string;
  openai_model?: string;
  api_provider?: ApiProvider;
  language?: string;
  session_id?: string;
  creativity?: CreativityLevel;
  job_description?: string;
  code_question_mode?: CodeQuestionMode;
}

export interface FollowUpStreamResponse extends GenerateQuestionResponse {
  is_follow_up: boolean;
  follow_up_number: number;
}

export interface ResumeProject {
  project_id: string;
  name: string;
  role: string;
  tech_stack: string[];
  summary: string;
  evidence: string[];
}

export interface ResumeResource {
  id: string;
  user_id: number;
  filename: string;
  content_text: string;
  projects: ResumeProject[];
  extraction_status: "ai" | "fallback" | "unknown";
  created_at: string;
  updated_at: string;
}

export interface UploadResumeResponse {
  resume: ResumeResource;
  message: string;
}

export interface ResumeDrillQuestionRequest {
  resume_id: string;
  project: ResumeProject;
  resume_summary?: string;
  question_number: number;
  questions_per_project: number;
  point_count?: number;
  followups_per_point?: number;
  point_number?: number;
  position: string;
  difficulty: Difficulty | null;
  user_id: number;
  openai_api_key: string;
  openai_model?: string;
  api_provider?: ApiProvider;
  language?: string;
  session_id?: string;
  creativity?: CreativityLevel;
}

export interface ResumeDrillFollowUpRequest extends ResumeDrillQuestionRequest {
  original_question: string;
  conversation_history: ConversationEntry[];
  topic_depth?: number;
  force_new_topic?: boolean;
}

export interface EvaluateFollowUpRequest {
  question_id: string;
  user_id: number;
  original_question: string;
  conversation_history: ConversationEntry[];
  session_id?: string;
  openai_api_key: string;
  openai_model?: string;
  api_provider?: ApiProvider;
  job_description?: string;
}

export interface EvaluationDetails {
  technical_accuracy: number;
  communication_clarity: number;
  completeness: number;
  practical_experience: number;
}

export interface EvaluateAnswerResponse {
  evaluation_id: string;
  score: number;
  feedback: string;
  strengths: string[];
  improvements: string[];
  keywords_covered: string[];
  keywords_missed: string[];
  evaluation_details: EvaluationDetails;
  created_at: string;
}

export interface InterviewRecord {
  id: string | null;
  question_content: string;
  answer: string;
  score: number;
  feedback: string;
  position: string;
  session_id: string | null;
  question_id: string;
  user_id: number;
  evaluation_details: EvaluationDetails;
  created_at: string | null;
}

export interface InterviewRecordSaveResponse {
  record_id: string;
  message: string;
}

export interface GetInterviewRecordsResponse {
  records: InterviewRecord[];
  total_count: number;
  pagination: Record<string, unknown>;
}

export interface StartSessionRequest {
  user_id: number;
  position: string;
  session_type?: SessionType;
}

export interface StartSessionResponse {
  session_id: string;
  user_id: number;
  position: string;
  status: string;
  started_at: string;
}

export interface SessionDetailResponse {
  session_id: string;
  user_id: number;
  position: string;
  status: string;
  session_type: SessionType;
  started_at: string;
  completed_at: string | null;
  records_count: number;
}

export interface CompleteSessionRequest {
  user_id: number;
}

export interface SessionSummary {
  total_questions: number;
  average_score: number;
  total_duration: number;
  strengths: string[];
  areas_for_improvement: string[];
}

export interface CompleteSessionResponse {
  session_id: string;
  status: string;
  completed_at: string;
  summary: SessionSummary;
}

// News Question Push related types
export interface NewsQuestion {
  id: string;
  content: string;
  position: string;
  difficulty: string;
  source_title: string;
  source_url: string;
  published_at: string;
  relevance_score: number;
  question_type: QuestionType;
  ai_reasoning: string;
  created_at: string;
}

export interface TrendingQuestionResponse {
  questions: NewsQuestion[];
  total_count: number;
}

export interface UserPreferences {
  preferred_position: string;
  difficulty_level: string;
  daily_question_goal: number;
  notification_settings: {
    daily_reminder: boolean;
    progress_updates: boolean;
    achievement_alerts: boolean;
  };
}

export interface PushHistory {
  userId: string;
  pushes: Array<{
    questionId: string;
    pushedAt: string;
    status: "pending" | "answered" | "dismissed";
    answeredAt?: string;
  }>;
}

// Progress Analytics types
export interface ProgressData {
  date: string;
  score: number;
  question_count: number;
}

export interface PositionBreakdown {
  position: string;
  question_count: number;
  average_score: number;
}

export interface ProgressStatistics {
  total_questions: number;
  average_score: number;
  improvement_rate: number;
  best_score: number;
  worst_score: number;
  current_streak: number;
  total_practice_time: number;
}

export interface GetProgressResponse {
  progress_data: ProgressData[];
  statistics: ProgressStatistics;
  position_breakdown: PositionBreakdown[];
}

export type NewsCategory = "ai" | "web_dev" | "mobile" | "devops" | "general_tech";

export interface RecoverableQuestion {
  question_id: string;
  content: string;
  status: "generating" | "interrupted" | "completed";
  position: string;
  difficulty: string;
  question_type: string;
  created_at: string;
}
