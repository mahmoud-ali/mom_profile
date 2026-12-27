CREATE OR REPLACE VIEW public.vw_applications_overview AS
WITH transitions_agg AS (
    SELECT
        t.application_id,
        COUNT(*) AS transitions_count,
        MAX(t."timestamp") AS last_status_change_at,
        MAX(t."timestamp") FILTER (WHERE t.to_status = 'under_processing') AS under_processing_at,
        MAX(t."timestamp") FILTER (WHERE t.to_status = 'committee_recommendation') AS transition_committee_at,
        MAX(t."timestamp") FILTER (WHERE t.to_status = 'undersecretary_recommendation') AS transition_undersecretary_at,
        MAX(t."timestamp") FILTER (WHERE t.to_status = 'approved') AS approved_at,
        MAX(t."timestamp") FILTER (WHERE t.to_status = 'rejected') AS rejected_at,
        MAX(t.duration_seconds) FILTER (WHERE t.to_status = 'submitted') AS duration_draft_to_submitted_sec,
        MAX(t.duration_seconds) FILTER (WHERE t.to_status = 'under_processing') AS duration_submitted_to_processing_sec,
        MAX(t.duration_seconds) FILTER (WHERE t.to_status = 'committee_recommendation') AS duration_processing_to_committee_sec,
        MAX(t.duration_seconds) FILTER (WHERE t.to_status = 'undersecretary_recommendation') AS duration_committee_to_undersecretary_sec,
        MAX(t.duration_seconds) FILTER (WHERE t.to_status IN ('approved', 'rejected')) AS duration_undersecretary_to_decision_sec,
        jsonb_agg(
            jsonb_build_object(
                'from_status', t.from_status,
                'to_status', t.to_status,
                'user', u.username,
                'timestamp', t."timestamp",
                'duration_seconds', t.duration_seconds
            )
            ORDER BY t."timestamp", t.id
        ) AS status_timeline
    FROM public.applications_applicationtransition t
    LEFT JOIN public.auth_user u ON u.id = t.user_id
    GROUP BY t.application_id
),
fields_agg AS (
    SELECT
        f.application_id,
        jsonb_object_agg(f.label, f.value ORDER BY f.id) AS form_fields_json
    FROM public.applications_applicationfield f
    WHERE f.label IS NOT NULL AND f.label <> ''
    GROUP BY f.application_id
)
SELECT
    a.id AS application_id,
    a.notes AS application_notes,
    COALESCE(fa.form_fields_json, '{}'::jsonb) AS form_fields_json,

    c.id AS company_id,
    c.name_ar AS company_name_ar,
    c.name_en AS company_name_en,
    c.company_type,
    CASE c.company_type
        WHEN 'exploration' THEN 'استكشاف'
        WHEN 'production' THEN 'إنتاج'
        WHEN 'tailings' THEN 'مخلفات'
        WHEN 'small' THEN 'صغير'
        ELSE c.company_type
    END AS company_type_ar,
    ag.id AS agreement_id,
    ag.agreement_no,
    ag.contract_type,

    at.id AS app_type_id,
    at.arabic_name AS app_type_arabic_name,
    at.verbose_name AS app_type_verbose_name,
    at.model_name AS app_type_model_name,

    a.status,
    CASE a.status
        WHEN 'draft' THEN 'مسودة'
        WHEN 'submitted' THEN 'مؤكد'
        WHEN 'under_processing' THEN 'قيد المعالجة'
        WHEN 'committee_recommendation' THEN 'توصية اللجنة'
        WHEN 'undersecretary_recommendation' THEN 'توصية وكيل الوزارة'
        WHEN 'approved' THEN 'معتمد'
        WHEN 'rejected' THEN 'مرفوض'
        ELSE a.status
    END AS status_ar,

    a.created_at,
    a.submitted_at,
    u_sub.username AS submitted_by,
    a.updated_at,
    a.reviewed_at,
    u_rev.username AS reviewed_by,

    ta.under_processing_at,
    ta.transition_committee_at,
    ta.transition_undersecretary_at,
    ta.approved_at,
    ta.rejected_at,
    ta.last_status_change_at,
    COALESCE(ta.transitions_count, 0) AS transitions_count,
    ta.duration_draft_to_submitted_sec,
    ta.duration_submitted_to_processing_sec,
    ta.duration_processing_to_committee_sec,
    ta.duration_committee_to_undersecretary_sec,
    ta.duration_undersecretary_to_decision_sec,
    COALESCE(ta.status_timeline, '[]'::jsonb) AS status_timeline,

    a.committee_recommendation,
    CASE a.committee_recommendation
        WHEN 'recommended' THEN 'موصى به'
        WHEN 'not_recommended' THEN 'غير موصى به'
        ELSE NULL
    END AS committee_recommendation_ar,
    a.committee_recommendation_notes,
    a.committee_recommended_at,
    u_com.username AS committee_recommended_by,
    NULLIF(a.committee_attachment, '') AS committee_attachment,

    a.undersecretary_recommendation,
    CASE a.undersecretary_recommendation
        WHEN 'recommended' THEN 'موصى به'
        WHEN 'not_recommended' THEN 'غير موصى به'
        ELSE NULL
    END AS undersecretary_recommendation_ar,
    a.undersecretary_recommendation_notes,
    a.undersecretary_recommended_at,
    u_us.username AS undersecretary_recommended_by,
    a.minister_decision
FROM public.applications_application a
INNER JOIN public.applications_applicationtype at ON at.id = a.app_type_id
INNER JOIN public.companies_agreement ag ON ag.id = a.agreement_id
INNER JOIN public.companies_company c ON c.id = ag.company_id
LEFT JOIN public.auth_user u_sub ON u_sub.id = a.submitted_by_id
LEFT JOIN public.auth_user u_rev ON u_rev.id = a.reviewed_by_id
LEFT JOIN public.auth_user u_com ON u_com.id = a.committee_recommended_by_id
LEFT JOIN public.auth_user u_us ON u_us.id = a.undersecretary_recommended_by_id
LEFT JOIN transitions_agg ta ON ta.application_id = a.id
LEFT JOIN fields_agg fa ON fa.application_id = a.id;
