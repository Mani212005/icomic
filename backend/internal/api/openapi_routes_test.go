package api_test

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
)

type routeManifest struct {
	Served [][2]string `json:"served"`
	Absent [][2]string `json:"absent"`
}

func routedByMux(handler http.Handler, method, path string) bool {
	path = strings.NewReplacer("{", "", "}", "").Replace(path)
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(method, path, nil))
	if rec.Code == http.StatusMethodNotAllowed {
		return false
	}
	return !(rec.Code == http.StatusNotFound && strings.TrimSpace(rec.Body.String()) == "404 page not found")
}

// TestOpenAPIRoutesAreRouted checks the routes listed in the manifest named by
// ICOMIC_ROUTE_MANIFEST (written by contracts/validate_test.py from the OpenAPI
// documents) against the real router. Handlers run against in-memory services
// and only routing is asserted, not handler responses.
func TestOpenAPIRoutesAreRouted(t *testing.T) {
	file := os.Getenv("ICOMIC_ROUTE_MANIFEST")
	if file == "" {
		t.Skip("ICOMIC_ROUTE_MANIFEST not set; run through make test-contracts")
	}
	raw, err := os.ReadFile(file)
	if err != nil {
		t.Fatal(err)
	}
	var manifest routeManifest
	if err := json.Unmarshal(raw, &manifest); err != nil {
		t.Fatal(err)
	}
	if len(manifest.Served) == 0 {
		t.Fatal("manifest lists no documented routes")
	}
	_, handler, _ := setupTestServer(true, "test-user")
	for _, route := range manifest.Served {
		if !routedByMux(handler, strings.ToUpper(route[0]), route[1]) {
			t.Errorf("documented route %s %s is not served by the router", route[0], route[1])
		}
	}
	for _, route := range manifest.Absent {
		if routedByMux(handler, strings.ToUpper(route[0]), route[1]) {
			t.Errorf("route %s %s must not be served by the router", route[0], route[1])
		}
	}
}
