# Team generation

The backend generates teams with the Teamable algorithms API (repository
[`algorithms`](https://github.com/Teamprojekt-MSI-BIT-SS26/algorithms)):
`POST /api/v1/courses/{id}/generate_teams/` sends the students of the course to the API and saves the
returned teams as a `TeamSet`.

The full documentation (interface, parameters, error codes, data mapping, result validation and tests)
is in the project documentation:

- [Integration and interface](https://teamprojekt-msi-bit-ss26.github.io/documentation/umsetzung/Backend-Integration/INTEGRATION_EN/)
  ([Deutsch](https://teamprojekt-msi-bit-ss26.github.io/documentation/umsetzung/Backend-Integration/INTEGRATION/))
- [Local backend tests](https://teamprojekt-msi-bit-ss26.github.io/documentation/umsetzung/Backend-Integration/TESTS_EN/)
  ([Deutsch](https://teamprojekt-msi-bit-ss26.github.io/documentation/umsetzung/Backend-Integration/TESTS/))

## Quick start

1. Start the algorithms API on port 8001 (see `algorithms/api/README.md` in the algorithms repository).
2. Set the plain API key in `.env` (see `sample.env`):
    ```
    TEAM_GENERATION_API_URL=http://localhost:8001/api/generate/teams/
    TEAM_GENERATION_API_KEY=<key>
    ```
3. Run the tests in `src`:
    ```bash
    python manage.py test app.tests -v 2
    ```
   The integration tests are skipped if the algorithms API is not running.

The code is in `src/app/services/team_generation.py`, the request parameters in
`src/app/serializers/team_generation.py` and the tests in `src/app/tests/`.

## Team formation settings (team size and criteria)

The settings dialog of the frontend sends `min_team_size`, `max_team_size`, `total_teams` and
`criteria`, most important first:

```json
{
  "min_team_size": 3, "max_team_size": 4, "total_teams": 7,
  "criteria": [
    { "type": "cluster", "attribute": 2 },
    { "type": "distribute", "attribute": 1 },
    { "type": "tokenism", "attribute": 3, "option": 7, "min_count": 2 }
  ]
}
```

The backend translates the criteria in this order into priorities of the priority algorithm
(`build_criteria_priorities`): `distribute` → diversity/diversify, `cluster` → diversity/concentrate,
`tokenism` → tokenization/min_of. `GET /api/v1/courses/{id}/team-generation-options/` returns the
number of students and the attributes with their values for the form.

Test course with attributes for every criterion:

```bash
python manage.py create_team_formation_test_course --instructor-email <e-mail>
```

The decisions and details are documented in `docu_teambildung_einstellungen.txt` in the frontend
repository.
