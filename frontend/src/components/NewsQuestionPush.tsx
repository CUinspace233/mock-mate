import { useState, useEffect, useRef } from "react";
import {
  Modal,
  ModalDialog,
  ModalClose,
  Box,
  Typography,
  Alert,
  Stack,
  Button,
  Tooltip,
} from "@mui/joy";
import { Newspaper } from "@mui/icons-material";
import NewsQuestionCard from "./NewsQuestionCard";
import { NewsQuestionPushService } from "../services/newsQuestionPushService";
import { getTrendingQuestions, fetchNewsManual } from "../api/api";
import type { ApiProvider, NewsQuestion } from "../types/interview";

interface NewsQuestionPushProps {
  userId: number;
  selectedPosition: string;
  onStartAnswering: (questionId: string, newsQuestion: NewsQuestion) => void;
  isInterviewActive: boolean;
  openaiApiKey: string;
  openaiModel: string;
  apiProvider: ApiProvider;
  compact?: boolean;
}

export default function NewsQuestionPush({
  userId,
  selectedPosition,
  onStartAnswering,
  isInterviewActive,
  openaiApiKey,
  openaiModel,
  apiProvider,
  compact = false,
}: NewsQuestionPushProps) {
  const [currentQuestion, setCurrentQuestion] = useState<NewsQuestion | null>(null);
  const [showPushModal, setShowPushModal] = useState(false);
  const [isServiceStarted, setIsServiceStarted] = useState(false);
  const [error, setError] = useState<string>("");
  const [isLoadingManual, setIsLoadingManual] = useState(false);

  const pushServiceRef = useRef<NewsQuestionPushService | null>(null);

  useEffect(() => {
    setIsServiceStarted(false);
  }, [userId]);

  useEffect(() => {
    if (!userId) {
      pushServiceRef.current?.stopPushService();
      pushServiceRef.current = null;
      return;
    }

    pushServiceRef.current?.stopPushService();
    pushServiceRef.current = new NewsQuestionPushService(userId);
    pushServiceRef.current.setCallbacks(
      (question: NewsQuestion) => {
        setCurrentQuestion(question);
        setShowPushModal(true);
      },
      (question: NewsQuestion) => {
        setCurrentQuestion(question);
        setShowPushModal(true);
      },
    );

    return () => {
      pushServiceRef.current?.stopPushService();
      pushServiceRef.current = null;
    };
  }, [userId]);

  useEffect(() => {
    // Start push (and browser notification permission) once the service exists and user is not in an interview
    if (pushServiceRef.current && !isInterviewActive && !isServiceStarted) {
      pushServiceRef.current
        .startPushService()
        .then(() => {
          setIsServiceStarted(true);
          setError("");
        })
        .catch((err) => {
          setError("Failed to start push service: " + err.message);
        });
    }
  }, [userId, isInterviewActive, isServiceStarted]);

  const handleStartAnswer = (questionId: string) => {
    if (pushServiceRef.current) {
      pushServiceRef.current.updatePushStatus(questionId, "answered");
    }
    setShowPushModal(false);

    if (currentQuestion) {
      onStartAnswering(questionId, currentQuestion);
    }
    setCurrentQuestion(null);
  };

  const handleDismiss = (questionId: string) => {
    if (pushServiceRef.current) {
      pushServiceRef.current.updatePushStatus(questionId, "dismissed");

      // Set reminder for 1 hour
      if (currentQuestion) {
        pushServiceRef.current.setReminder(currentQuestion);
      }
    }
    setShowPushModal(false);
    setCurrentQuestion(null);
  };

  const handleCloseModal = () => {
    setShowPushModal(false);
  };

  const handleManualFetch = async () => {
    if (!openaiApiKey.trim()) {
      setError("Please set your API Key first to use Daily Trending Question");
      return;
    }

    setIsLoadingManual(true);
    setError("");

    try {
      // Trigger news fetch + question generation with user's API key
      await fetchNewsManual(openaiApiKey, openaiModel, apiProvider);

      const response = await getTrendingQuestions({
        position: selectedPosition,
        limit: 1,
        days_back: 7,
      });

      if (response.questions.length === 0) {
        setError("No related news question, please try again later");
        return;
      }

      const question = response.questions[0];
      if (!question) {
        setError("No related news question, please try again later");
        return;
      }
      setCurrentQuestion(question);
      setShowPushModal(true);
    } catch (err: unknown) {
      setError(
        "Failed to fetch news question: " + (err instanceof Error ? err.message : "network error"),
      );
    } finally {
      setIsLoadingManual(false);
    }
  };

  const ManualFetchButton = () => {
    const button = (
      <Button
        variant="outlined"
        color="primary"
        size="sm"
        onClick={handleManualFetch}
        loading={isLoadingManual}
        startDecorator={!compact && !isLoadingManual && <Newspaper />}
        aria-label={compact ? "Daily Trending Question" : undefined}
        sx={{
          width: compact ? 44 : "100%",
          minWidth: compact ? 44 : 0,
          px: compact ? 0 : undefined,
          justifyContent: "center",
        }}
      >
        {compact
          ? !isLoadingManual && <Newspaper fontSize="small" />
          : isLoadingManual
            ? "Fetching..."
            : "Daily Trending Question"}
      </Button>
    );

    return compact ? (
      <Tooltip title="Daily Trending Question" placement="right">
        {button}
      </Tooltip>
    ) : (
      button
    );
  };

  return (
    <>
      <Box sx={{ width: "100%" }}>{ManualFetchButton()}</Box>

      {/* Error Alert */}
      {error && (
        <Alert color="warning" variant="soft" sx={{ mb: 2 }}>
          <Typography level="body-sm">{error}</Typography>
          <Button size="sm" variant="plain" onClick={() => setError("")} sx={{ ml: 1 }}>
            Close
          </Button>
        </Alert>
      )}

      {/* Push Statistics (optional debug info) */}
      {import.meta.env.VITE_NODE_ENV === "development" && pushServiceRef.current && (
        <Stack direction="row" spacing={1} sx={{ mb: 1 }}>
          <Typography level="body-xs" color="neutral">
            Push service status: {isServiceStarted ? "✅ Active" : "⏸️ Not started"}
          </Typography>
        </Stack>
      )}

      {/* Push Modal */}
      <Modal
        open={showPushModal && currentQuestion !== null}
        onClose={handleCloseModal}
        sx={{
          display: "flex",
          justifyContent: "center",
          alignItems: "center",
          p: 2,
        }}
      >
        <ModalDialog
          variant="outlined"
          sx={{
            maxWidth: "95vw",
            maxHeight: "95vh",
            overflow: "auto",
            p: 0,
            pt: 5,
          }}
        >
          <ModalClose />
          <Box sx={{ p: 1 }}>
            {currentQuestion && (
              <NewsQuestionCard
                question={currentQuestion}
                onAnswer={handleStartAnswer}
                onDismiss={handleDismiss}
              />
            )}
          </Box>
        </ModalDialog>
      </Modal>
    </>
  );
}
