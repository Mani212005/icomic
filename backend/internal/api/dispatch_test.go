package api

import (
	"bytes"
	"errors"
	"log"
	"strings"
	"testing"

	"icomic/backend/gen"
	"icomic/backend/internal/domain"
)

func TestUncertainProviderOutcomeRecognizesStructuredSafeError(t *testing.T) {
	if !uncertainProviderOutcome(&gen.AIServiceError{Code: "OUTCOME_UNKNOWN", Message: "The generation outcome could not be confirmed."}) {
		t.Fatal("structured unknown-outcome error must keep the generation uncertain")
	}
	if uncertainProviderOutcome(&gen.AIServiceError{Code: "UPSTREAM_UNAVAILABLE", Message: "Generation service is temporarily unavailable."}) {
		t.Fatal("ordinary upstream failures must not be treated as uncertain")
	}
	if !uncertainProviderOutcome(errors.New("provider outcome is unknown")) {
		t.Fatal("legacy unknown-outcome errors must remain uncertain")
	}
}

func TestGenerationFailureLogCorrelatesWithoutPersonalData(t *testing.T) {
	var output bytes.Buffer
	previous := log.Writer()
	log.SetOutput(&output)
	t.Cleanup(func() { log.SetOutput(previous) })
	job := &domain.GenerationJob{
		ID: "fixture-job", ProjectID: "fixture-project", JobType: "painted_page",
		UserID: "c51ffea1-d468-4cc5-a025-396cc39b7924",
	}
	cause := &gen.AIServiceError{
		Code: "OUTCOME_UNKNOWN", Message: "private prompt sentinel and fixture-credential",
	}
	logGenerationFailure(job, cause, "uncertain", nil, nil)
	line := output.String()
	if !strings.Contains(line, "job_id=fixture-job project_id=fixture-project type=painted_page state=uncertain code=OUTCOME_UNKNOWN") {
		t.Fatalf("expected correlated diagnostic: %q", line)
	}
	for _, secret := range []string{job.UserID, "private prompt sentinel", "fixture-credential"} {
		if strings.Contains(line, secret) {
			t.Fatalf("ordinary failure log leaks %q: %q", secret, line)
		}
	}
}
