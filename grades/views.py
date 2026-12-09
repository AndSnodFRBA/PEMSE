from django.conf import settings
from django.contrib import messages
from django.shortcuts import render, redirect, get_object_or_404
from django.http import HttpResponse, HttpResponseForbidden
from django.urls import reverse
from django.utils import timezone

from staff.mixins import staff_required
from instructor.mixins import instructor_required
from django.contrib.auth.decorators import login_required

from students.models import Student
from courses.models import Course, CourseEnrollment
from instructor.models import InstructorCourseAssignment

from .models import (
    GradeBook, QuizGrade, SectionExamGrade, WorksheetGrade, SkillsGrade, ParticipationDeduction,
)
from .forms import (
    QuizGradeForm, SectionExamGradeForm, WorksheetGradeForm, SkillsGradeForm,
    ParticipationDeductionForm,
)
from .audit import log_grade_change


def _student_current_course(student):
    enrollment = CourseEnrollment.objects.filter(student=student).select_related('course').first()
    return enrollment.course if enrollment else None


def _get_or_none_gradebook(student):
    course = _student_current_course(student)
    if not course:
        return None, None
    gb = GradeBook.objects.filter(student=student, course=course).first()
    return gb, course


def _can_enter_grades(user, course):
    """Staff can always enter grades. Instructors need an active course
    assignment with can_enter_grades=True — grants quiz/skills entry only."""
    if user.is_office_staff:
        return True
    if not course:
        return False
    return InstructorCourseAssignment.objects.filter(
        instructor=user, course=course, is_active=True, can_enter_grades=True,
    ).exists()


def certificate_requirements_checklist(student, enrollment, gradebook, completion_record):
    """The 5 conditions gating certificate generation — broader than
    GradeBook.meets_completion_requirements, which only covers the 3
    grade-based conditions (overall/section-exams/final). Certificate
    issuance also needs hours verified and paperwork complete. Tuition
    balance is tracked separately and is not a completion requirement."""

    is_clinical_course = enrollment.course.licensure in ('AEMT', 'PARA')
    section_exams = gradebook.section_exam_grades.filter(is_final_exam=False)
    section_exams_passing = section_exams.filter(score__gte=75).count()
    section_exams_total = section_exams.count()

    hours_complete = (not is_clinical_course) or (completion_record.verification_date is not None)
    paperwork_complete = student.enrollment_complete

    items = [
        {
            'label': 'Overall grade 75%+',
            'met': gradebook.is_passing,
            'detail': f'Current: {gradebook.overall_grade}%' if gradebook.overall_grade is not None else 'Not yet calculable',
        },
        {
            'label': 'All section exams 75%+',
            'met': bool(gradebook.section_exams_all_passing),
            'detail': f'{section_exams_passing} of {section_exams_total} passing',
        },
        {
            'label': 'Final exam 75%+',
            'met': gradebook.final_exam_score is not None and gradebook.final_exam_score >= 75,
            'detail': f'Score: {gradebook.final_exam_score}%' if gradebook.final_exam_score is not None else 'Not yet taken',
        },
        {
            'label': 'Field/clinical hours complete (for EMT/AEMT)',
            'met': hours_complete,
            'detail': 'N/A for this course' if not is_clinical_course else (
                'Verified by staff' if hours_complete else 'Not yet verified'
            ),
        },
        {
            'label': 'All required paperwork submitted',
            'met': paperwork_complete,
            'detail': 'Complete' if paperwork_complete else 'Incomplete',
        },
    ]
    all_met = all(item['met'] for item in items)
    return items, all_met


def _notify_staff_if_at_risk(gradebook):
    """Notify staff when a grade drops a student below passing.
    Skips a staff member who already has an unread notification for this
    student — otherwise every subsequent grade edit while they remain below
    75% would re-spam the whole staff list."""
    if gradebook.overall_grade is None or gradebook.overall_grade >= 75:
        return
    from students.models import Student, StudentNotification
    title = f'{gradebook.student.get_full_name()} grade dropped below passing'
    for staff_user in Student.objects.filter(role__in=[Student.Role.STAFF, Student.Role.ADMIN]):
        already_notified = StudentNotification.objects.filter(
            student=staff_user, notif_type='general', title=title, is_read=False,
        ).exists()
        if not already_notified:
            StudentNotification.create(
                student=staff_user,
                notif_type='general',
                title=title,
                body=f'Current overall grade: {gradebook.overall_grade}%',
                link=f'/staff/grades/{gradebook.student_id}/',
            )


# ── Staff views ─────────────────────────────────────────────────────────────

@staff_required
def staff_grade_overview(request):
    course_filter = request.GET.get('course') or ''
    courses = Course.objects.filter(is_active=True).order_by('option_number')

    selected_course = None
    if course_filter:
        selected_course = Course.objects.filter(pk=course_filter).first()
    elif courses.exists():
        selected_course = courses.first()

    rows = []
    if selected_course:
        enrollments = CourseEnrollment.objects.filter(course=selected_course).select_related('student').order_by(
            'student__last_name', 'student__first_name'
        )
        for enrollment in enrollments:
            student = enrollment.student
            gb = GradeBook.objects.filter(student=student, course=selected_course).first()
            rows.append({'student': student, 'gradebook': gb})

    return render(request, 'grades/staff_overview.html', {
        'all_courses': courses,
        'selected_course': selected_course,
        'rows': rows,
    })


@staff_required
def staff_gradebook_detail(request, student_id):
    student = get_object_or_404(Student, pk=student_id, role=Student.Role.STUDENT)
    gb, course = _get_or_none_gradebook(student)
    course_ended = bool(course and course.end_date and course.end_date < timezone.now().date())

    checklist, certificate_available = None, False
    enrollment = None
    if gb and course:
        from students.models import CourseCompletionRecord
        enrollment = CourseEnrollment.objects.filter(student=student, course=course).first()
        completion_record = CourseCompletionRecord.objects.filter(student=student, course=course).first()
        if enrollment and completion_record:
            checklist, certificate_available = certificate_requirements_checklist(
                student, enrollment, gb, completion_record
            )

    return render(request, 'grades/staff_gradebook_detail.html', {
        'student': student,
        'course': course,
        'gb': gb,
        'course_ended': course_ended,
        'checklist': checklist,
        'certificate_available': certificate_available,
    })


@staff_required
def staff_gradebook_create(request, student_id):
    student = get_object_or_404(Student, pk=student_id, role=Student.Role.STUDENT)
    if request.method == 'POST':
        course = _student_current_course(student)
        if not course:
            messages.error(request, f'{student.get_full_name()} is not enrolled in a course yet.')
        else:
            GradeBook.objects.get_or_create(student=student, course=course)
            messages.success(request, 'Gradebook created.')
    return redirect('staff_gradebook_detail', student_id=student.pk)


def _copy_gradebook_structure(source_gb, dest_gb, entered_by):
    """
    Copy grade structure from source_gb into dest_gb.
    Scores are reset to blank/NC for items not already entered in dest_gb.
    Items already entered in dest_gb are left untouched.
    """
    # --- Quizzes ---
    existing_quiz_numbers = set(dest_gb.quiz_grades.values_list('quiz_number', flat=True))
    for q in source_gb.quiz_grades.all():
        if q.quiz_number in existing_quiz_numbers:
            continue
        existing_quiz_numbers.add(q.quiz_number)
        QuizGrade.objects.create(
            gradebook=dest_gb,
            quiz_number=q.quiz_number,
            quiz_name=q.quiz_name,
            status=QuizGrade.Status.NOT_COMPLETED,
            score=None,
            attempt_number=1,
            was_reset=False,
            missed_excused=False,
            missed_unexcused=False,
            date_taken=None,
            notes='',
            entered_by=entered_by,
        )

    # --- Section exams ---
    existing_exam_numbers = set(dest_gb.section_exam_grades.values_list('exam_number', flat=True))
    existing_exam_names = set(dest_gb.section_exam_grades.values_list('exam_name', flat=True))
    existing_has_final = dest_gb.section_exam_grades.filter(is_final_exam=True).exists()
    for e in source_gb.section_exam_grades.all():
        if e.is_final_exam and existing_has_final:
            continue
        if not e.is_final_exam and (e.exam_number in existing_exam_numbers
                                    or e.exam_name in existing_exam_names):
            continue
        existing_exam_numbers.add(e.exam_number)
        existing_exam_names.add(e.exam_name)
        if e.is_final_exam:
            existing_has_final = True
        SectionExamGrade.objects.create(
            gradebook=dest_gb,
            exam_name=e.exam_name,
            exam_number=e.exam_number,
            is_final_exam=e.is_final_exam,
            status=SectionExamGrade.Status.NOT_COMPLETED,
            score=None,
            was_reset=False,
            reset_count=0,
            date_taken=None,
            notes='',
            entered_by=entered_by,
        )

    # --- Clean up blank duplicate exams (same name, no score, not completed) ---
    seen_names = set()
    for ex in dest_gb.section_exam_grades.order_by('pk'):
        if ex.is_final_exam:
            continue
        if ex.exam_name in seen_names and ex.score is None \
                and ex.status == SectionExamGrade.Status.NOT_COMPLETED:
            ex.delete()
        else:
            seen_names.add(ex.exam_name)

    # --- Worksheets ---
    existing_worksheet_names = set(dest_gb.worksheet_grades.values_list('assignment_name', flat=True))
    for w in source_gb.worksheet_grades.all():
        if w.assignment_name in existing_worksheet_names:
            continue
        existing_worksheet_names.add(w.assignment_name)
        WorksheetGrade.objects.create(
            gradebook=dest_gb,
            assignment_name=w.assignment_name,
            score=0,
            date_submitted=None,
            notes='',
            entered_by=entered_by,
        )

    # --- Skills ---
    existing_skill_names = set(dest_gb.skills_grades.values_list('skill_name', flat=True))
    for s in source_gb.skills_grades.all():
        if s.skill_name in existing_skill_names:
            continue
        existing_skill_names.add(s.skill_name)
        SkillsGrade.objects.create(
            gradebook=dest_gb,
            skill_name=s.skill_name,
            score=0,
            passed=False,
            attempt_number=1,
            date_evaluated=None,
            evaluator_name='',
            notes='',
            entered_by=entered_by,
        )

    # --- Participation deductions (append only if none yet) ---
    if not dest_gb.participation_deductions.exists():
        for d in source_gb.participation_deductions.all():
            ParticipationDeduction.objects.create(
                gradebook=dest_gb,
                reason=d.reason,
                points=d.points,
                date=d.date,
                notes=d.notes,
                recorded_by=entered_by,
            )


@staff_required
def staff_gradebook_copy_course(request, course_id):
    """
    Bulk copy: pick a source gradebook (from any prior course) as the template,
    then create/update gradebooks for every student enrolled in the destination course.
    Items already entered for a student are left untouched; new items are added with blank scores.
    """
    dest_course = get_object_or_404(Course, pk=course_id)
    enrolled_students = list(
        CourseEnrollment.objects.filter(course=dest_course)
        .select_related('student')
        .order_by('student__last_name', 'student__first_name')
    )

    # Find a sample source gradebook — any gradebook from a different course
    # We just need the structure (quiz names/numbers, exam names, etc.)
    source_courses = Course.objects.filter(
        gradebooks__isnull=False
    ).exclude(pk=dest_course.pk).distinct().order_by('-start_date')

    if request.method == 'POST':
        source_course_id = request.POST.get('source_course')
        if not source_course_id:
            messages.error(request, 'Please select a source course.')
            return redirect('staff_gradebook_copy_course', course_id=course_id)

        source_course = get_object_or_404(Course, pk=source_course_id)
        # Use the first available gradebook from that course as the structure template
        template_gb = GradeBook.objects.filter(course=source_course).first()
        if not template_gb:
            messages.error(request, 'No gradebook found for that course to copy from.')
            return redirect('staff_gradebook_copy_course', course_id=course_id)

        copied = 0
        skipped = 0
        for enrollment in enrolled_students:
            student = enrollment.student
            dest_gb, _ = GradeBook.objects.get_or_create(student=student, course=dest_course)
            if dest_gb.is_finalized:
                skipped += 1
                continue
            _copy_gradebook_structure(template_gb, dest_gb, request.user)
            log_grade_change(
                gradebook=dest_gb,
                changed_by=request.user,
                change_type='create',
                model_name='GradeBook',
                record_id=dest_gb.pk,
                notes=f'Structure copied from {source_course.name} (template gradebook #{template_gb.pk})',
            )
            copied += 1

        msg = f'Gradebook structure copied to {copied} student(s) in {dest_course.name}.'
        if skipped:
            msg += f' {skipped} finalized gradebook(s) were skipped.'
        messages.success(request, msg)
        return redirect('staff_grade_overview')

    return render(request, 'grades/staff_gradebook_copy_course.html', {
        'dest_course': dest_course,
        'enrolled_students': [e.student for e in enrolled_students],
        'source_courses': source_courses,
    })


@login_required
def staff_quiz_edit(request, student_id, quiz_number):
    student = get_object_or_404(Student, pk=student_id, role=Student.Role.STUDENT)
    gb, course = _get_or_none_gradebook(student)
    if not _can_enter_grades(request.user, course):
        return HttpResponseForbidden('You do not have permission to enter grades for this course.')

    is_staff = request.user.is_office_staff
    detail_url_name = 'staff_gradebook_detail' if is_staff else 'instructor_gradebook_detail'
    template_ctx = {
        'base_template': 'staff/base_staff.html' if is_staff else 'instructor/base_instructor.html',
        'topbar_class':  'staff-topbar' if is_staff else 'inst-topbar',
        'title_class':   'staff-page-title' if is_staff else 'inst-page-title',
        'detail_url_name': detail_url_name,
    }

    if not gb:
        messages.error(request, 'Create a gradebook for this student first.')
        return redirect(detail_url_name, student_id=student.pk)

    quiz_number = int(quiz_number)
    instance = QuizGrade.objects.filter(gradebook=gb, quiz_number=quiz_number).first()

    if request.method == 'POST':
        if gb.is_finalized:
            return HttpResponseForbidden('Gradebook is finalized')
        was_create = instance is None
        old_score = instance.score if instance else ''
        was_reset_before = instance.was_reset if instance else False
        is_new_reset = bool(request.POST.get('was_reset')) and not was_reset_before
        if is_new_reset and gb.quiz_resets_remaining <= 0:
            messages.error(request, 'This student has used all 5 quiz resets allowed per the handbook')
            form = QuizGradeForm(request.POST, instance=instance)
            return render(request, 'grades/staff_quiz_form.html', {
                'student': student, 'gb': gb, 'form': form, 'quiz_number': quiz_number, 'instance': instance,
                **template_ctx,
            })
        form = QuizGradeForm(request.POST, instance=instance)
        if form.is_valid():
            obj = form.save(commit=False)
            obj.gradebook = gb
            obj.quiz_number = quiz_number
            obj.entered_by = request.user
            obj.score = form.cleaned_data['score']
            obj.save()
            log_grade_change(
                gb, request.user, 'create' if was_create else 'update', 'QuizGrade', obj.pk,
                field_name='score', old_value=old_score, new_value=obj.score,
            )
            if is_new_reset and gb.quiz_resets_remaining == 1:
                messages.warning(request, 'This student has 1 quiz reset remaining')
            _notify_staff_if_at_risk(gb)
            messages.success(request, f'Quiz {quiz_number} grade saved.')
            return redirect(detail_url_name, student_id=student.pk)
    else:
        initial = {'quiz_name': f'Quiz {quiz_number}'} if not instance else None
        form = QuizGradeForm(instance=instance, initial=initial)

    return render(request, 'grades/staff_quiz_form.html', {
        'student': student, 'gb': gb, 'form': form, 'quiz_number': quiz_number, 'instance': instance,
        **template_ctx,
    })


@staff_required
def staff_exam_edit(request, student_id, exam_id):
    student = get_object_or_404(Student, pk=student_id, role=Student.Role.STUDENT)
    gb, course = _get_or_none_gradebook(student)
    if not gb:
        messages.error(request, 'Create a gradebook for this student first.')
        return redirect('staff_gradebook_detail', student_id=student.pk)

    instance = None
    if exam_id != 'new':
        instance = get_object_or_404(SectionExamGrade, pk=exam_id, gradebook=gb)

    if request.method == 'POST':
        if gb.is_finalized:
            return HttpResponseForbidden('Gradebook is finalized')
        was_create = instance is None
        old_score = instance.score if instance else ''
        was_reset_before = instance.was_reset if instance else False
        is_final = bool(request.POST.get('is_final_exam'))
        is_new_reset = bool(request.POST.get('was_reset')) and not was_reset_before and not is_final
        if is_new_reset and gb.exam_resets_remaining <= 0:
            messages.error(request, 'This student has used both section exam resets allowed per the handbook')
            form = SectionExamGradeForm(request.POST, instance=instance)
            reset_warning = instance and instance.reset_count >= 2
            return render(request, 'grades/staff_exam_form.html', {
                'student': student, 'gb': gb, 'form': form, 'instance': instance, 'reset_warning': reset_warning,
            })
        form = SectionExamGradeForm(request.POST, instance=instance)
        if form.is_valid():
            obj = form.save(commit=False)
            obj.gradebook = gb
            obj.entered_by = request.user
            obj.score = form.cleaned_data['score']
            obj.save()
            log_grade_change(
                gb, request.user, 'create' if was_create else 'update', 'SectionExamGrade', obj.pk,
                field_name='score', old_value=old_score, new_value=obj.score,
            )
            _notify_staff_if_at_risk(gb)
            messages.success(request, 'Exam grade saved.')
            return redirect('staff_gradebook_detail', student_id=student.pk)
    else:
        form = SectionExamGradeForm(instance=instance)

    reset_warning = instance and instance.reset_count >= 2
    return render(request, 'grades/staff_exam_form.html', {
        'student': student, 'gb': gb, 'form': form, 'instance': instance, 'reset_warning': reset_warning,
    })


@staff_required
def staff_worksheet_edit(request, student_id, worksheet_id):
    student = get_object_or_404(Student, pk=student_id, role=Student.Role.STUDENT)
    gb, course = _get_or_none_gradebook(student)
    if not gb:
        messages.error(request, 'Create a gradebook for this student first.')
        return redirect('staff_gradebook_detail', student_id=student.pk)

    instance = None
    if worksheet_id != 'new':
        instance = get_object_or_404(WorksheetGrade, pk=worksheet_id, gradebook=gb)

    if request.method == 'POST':
        if gb.is_finalized:
            return HttpResponseForbidden('Gradebook is finalized')
        was_create = instance is None
        old_score = instance.score if instance else ''
        form = WorksheetGradeForm(request.POST, instance=instance)
        if form.is_valid():
            obj = form.save(commit=False)
            obj.gradebook = gb
            obj.entered_by = request.user
            obj.save()
            log_grade_change(
                gb, request.user, 'create' if was_create else 'update', 'WorksheetGrade', obj.pk,
                field_name='score', old_value=old_score, new_value=obj.score,
            )
            _notify_staff_if_at_risk(gb)
            messages.success(request, 'Worksheet grade saved.')
            return redirect('staff_gradebook_detail', student_id=student.pk)
    else:
        form = WorksheetGradeForm(instance=instance)

    return render(request, 'grades/staff_worksheet_form.html', {
        'student': student, 'gb': gb, 'form': form, 'instance': instance,
    })


@login_required
def staff_skill_edit(request, student_id, skill_id):
    student = get_object_or_404(Student, pk=student_id, role=Student.Role.STUDENT)
    gb, course = _get_or_none_gradebook(student)
    if not _can_enter_grades(request.user, course):
        return HttpResponseForbidden('You do not have permission to enter grades for this course.')

    is_staff = request.user.is_office_staff
    detail_url_name = 'staff_gradebook_detail' if is_staff else 'instructor_gradebook_detail'
    template_ctx = {
        'base_template': 'staff/base_staff.html' if is_staff else 'instructor/base_instructor.html',
        'topbar_class':  'staff-topbar' if is_staff else 'inst-topbar',
        'title_class':   'staff-page-title' if is_staff else 'inst-page-title',
        'detail_url_name': detail_url_name,
    }

    if not gb:
        messages.error(request, 'Create a gradebook for this student first.')
        return redirect(detail_url_name, student_id=student.pk)

    instance = None
    if skill_id != 'new':
        instance = get_object_or_404(SkillsGrade, pk=skill_id, gradebook=gb)

    if request.method == 'POST':
        if gb.is_finalized:
            return HttpResponseForbidden('Gradebook is finalized')
        was_create = instance is None
        old_score = instance.score if instance else ''
        form = SkillsGradeForm(request.POST, instance=instance)
        if form.is_valid():
            obj = form.save(commit=False)
            obj.gradebook = gb
            obj.entered_by = request.user
            obj.save()
            log_grade_change(
                gb, request.user, 'create' if was_create else 'update', 'SkillsGrade', obj.pk,
                field_name='score', old_value=old_score, new_value=obj.score,
            )
            _notify_staff_if_at_risk(gb)
            messages.success(request, 'Skills grade saved.')
            return redirect(detail_url_name, student_id=student.pk)
    else:
        form = SkillsGradeForm(instance=instance)

    return render(request, 'grades/staff_skill_form.html', {
        'student': student, 'gb': gb, 'form': form, 'instance': instance,
        **template_ctx,
    })


@staff_required
def staff_participation_deduct(request, student_id):
    student = get_object_or_404(Student, pk=student_id, role=Student.Role.STUDENT)
    gb, course = _get_or_none_gradebook(student)
    if not gb:
        messages.error(request, 'Create a gradebook for this student first.')
        return redirect('staff_gradebook_detail', student_id=student.pk)

    if request.method == 'POST':
        if gb.is_finalized:
            return HttpResponseForbidden('Gradebook is finalized')
        form = ParticipationDeductionForm(request.POST)
        if form.is_valid():
            old_participation = gb.participation_score
            obj = form.save(commit=False)
            obj.gradebook = gb
            obj.recorded_by = request.user
            obj.save()
            gb.refresh_from_db()
            log_grade_change(
                gb, request.user, 'create', 'ParticipationDeduction', obj.pk,
                field_name='participation_score', old_value=old_participation, new_value=gb.participation_score,
                notes=f'{obj.get_reason_display()} (-{obj.points})',
            )
            _notify_staff_if_at_risk(gb)
            messages.success(request, 'Deduction recorded.')
            return redirect('staff_gradebook_detail', student_id=student.pk)
    else:
        form = ParticipationDeductionForm()

    return render(request, 'grades/staff_participation_form.html', {
        'student': student, 'gb': gb, 'form': form,
    })


@staff_required
def finalize_gradebook(request, student_id):
    gradebook = get_object_or_404(GradeBook, student_id=student_id)
    if request.method == 'POST':
        gradebook.is_finalized = True
        gradebook.finalized_at = timezone.now()
        gradebook.finalized_by = request.user
        gradebook.finalized_notes = request.POST.get('notes', '')
        gradebook.save()
        log_grade_change(
            gradebook, request.user, 'update', 'GradeBook', gradebook.pk,
            field_name='is_finalized', old_value=False, new_value=True, notes='Gradebook finalized',
        )
        messages.success(request, f'Gradebook finalized for {gradebook.student.get_full_name()}.')
        return redirect('staff_gradebook_detail', student_id=student_id)
    return render(request, 'grades/finalize_confirm.html', {'gradebook': gradebook})


@staff_required
def unfinalize_gradebook(request, student_id):
    gradebook = get_object_or_404(GradeBook, student_id=student_id)
    if request.method == 'POST':
        reason = request.POST.get('reason', '').strip()
        if not reason:
            messages.error(request, 'A reason is required to unlock a finalized gradebook.')
            return redirect('staff_gradebook_detail', student_id=student_id)
        gradebook.is_finalized = False
        gradebook.finalized_at = None
        gradebook.finalized_by = None
        gradebook.finalized_notes = ''
        gradebook.save()
        log_grade_change(
            gradebook, request.user, 'update', 'GradeBook', gradebook.pk,
            field_name='is_finalized', old_value=True, new_value=False, notes=f'Unlocked: {reason}',
        )
        messages.success(request, 'Gradebook unlocked.')
    return redirect('staff_gradebook_detail', student_id=student_id)


# ── Bulk / Mass grade entry ─────────────────────────────────────────────────

# Standardised assignment list for every course
BULK_QUIZZES = list(range(1, 42))  # Quiz 1 – 41

BULK_EXAMS = [
    {'label': 'Section Exam 1',  'number': 1,    'is_final': False},
    {'label': 'Section Exam 2',  'number': 2,    'is_final': False},
    {'label': 'Section Exam 3',  'number': 3,    'is_final': False},
    {'label': 'Section Exam 4',  'number': 4,    'is_final': False},
    {'label': 'Section Exam 5',  'number': 5,    'is_final': False},
    {'label': 'Section Exam 6A', 'number': 61,   'is_final': False},
    {'label': 'Section Exam 6B', 'number': 62,   'is_final': False},
    {'label': 'Section Exam 7A', 'number': 71,   'is_final': False},
    {'label': 'Section Exam 7B', 'number': 72,   'is_final': False},
    {'label': 'Section Exam 8',  'number': 8,    'is_final': False},
    {'label': 'Section Exam 9',  'number': 9,    'is_final': False},
    {'label': 'Final Exam',      'number': None,  'is_final': True},
]


@staff_required
def staff_bulk_grade_entry(request, course_id):
    """
    Bulk / mass grade entry — one page shows every student in the course with
    a column per assignment.  Staff enter scores or mark "NC" (not completed).
    """
    from django.db import transaction

    course = get_object_or_404(Course, pk=course_id)

    enrollments = (
        CourseEnrollment.objects
        .filter(course=course)
        .select_related('student')
        .order_by('student__last_name', 'student__first_name')
    )

    # ── Build/refresh gradebooks so every enrolled student has one ──
    student_list = [e.student for e in enrollments]
    gradebooks = {}
    for student in student_list:
        gb, _ = GradeBook.objects.get_or_create(student=student, course=course)
        gradebooks[student.pk] = gb

    # ── POST: save grid ─────────────────────────────────────────────
    if request.method == 'POST':
        if not student_list:
            messages.error(request, 'No students enrolled.')
            return redirect('staff_bulk_grade_entry', course_id=course.pk)

        with transaction.atomic():
            for student in student_list:
                gb = gradebooks[student.pk]
                if gb.is_finalized:
                    continue  # silently skip locked gradebooks

                # Save quiz grades
                for qnum in BULK_QUIZZES:
                    key_score  = f'q_{student.pk}_{qnum}_score'
                    key_status = f'q_{student.pk}_{qnum}_status'
                    raw_score  = request.POST.get(key_score, '').strip()
                    is_nc      = request.POST.get(key_status) == 'nc'

                    if not raw_score and not is_nc:
                        continue  # nothing entered for this cell — leave alone

                    try:
                        score_val = None if is_nc else float(raw_score)
                    except ValueError:
                        continue  # bad input — skip

                    instance, created = QuizGrade.objects.get_or_create(
                        gradebook=gb,
                        quiz_number=qnum,
                        defaults={
                            'quiz_name': f'Quiz {qnum}',
                            'entered_by': request.user,
                        },
                    )
                    old_score  = instance.score
                    old_status = instance.status

                    instance.status = QuizGrade.Status.NOT_COMPLETED if is_nc else QuizGrade.Status.COMPLETED
                    instance.score  = score_val
                    instance.entered_by = request.user
                    instance.quiz_name = f'Quiz {qnum}'
                    instance.save()

                    log_grade_change(
                        gb, request.user,
                        'create' if created else 'update',
                        'QuizGrade', instance.pk,
                        field_name='score',
                        old_value=f'{old_score} ({old_status})' if not created else '',
                        new_value=f'{instance.score} ({instance.status})',
                        notes='bulk entry',
                    )

                # Save exam grades
                for exam_def in BULK_EXAMS:
                    enum   = exam_def['number']
                    is_fin = exam_def['is_final']
                    elabel = exam_def['label']
                    # key uses number for section exams, 'final' for final
                    ekey = 'final' if is_fin else enum
                    key_score  = f'e_{student.pk}_{ekey}_score'
                    key_status = f'e_{student.pk}_{ekey}_status'
                    raw_score  = request.POST.get(key_score, '').strip()
                    is_nc      = request.POST.get(key_status) == 'nc'

                    if not raw_score and not is_nc:
                        continue

                    try:
                        score_val = None if is_nc else float(raw_score)
                    except ValueError:
                        continue

                    if is_fin:
                        instance = SectionExamGrade.objects.filter(
                            gradebook=gb, is_final_exam=True
                        ).first()
                        created = False
                        if not instance:
                            instance = SectionExamGrade(gradebook=gb, is_final_exam=True, entered_by=request.user)
                            created = True
                    else:
                        instance, created = SectionExamGrade.objects.get_or_create(
                            gradebook=gb,
                            exam_number=enum,
                            is_final_exam=False,
                            defaults={'entered_by': request.user},
                        )

                    old_score  = instance.score
                    old_status = instance.status if not created else ''

                    instance.exam_name  = elabel
                    instance.status     = SectionExamGrade.Status.NOT_COMPLETED if is_nc else SectionExamGrade.Status.COMPLETED
                    instance.score      = score_val
                    instance.entered_by = request.user
                    instance.save()

                    log_grade_change(
                        gb, request.user,
                        'create' if created else 'update',
                        'SectionExamGrade', instance.pk,
                        field_name='score',
                        old_value=f'{old_score} ({old_status})' if not created else '',
                        new_value=f'{instance.score} ({instance.status})',
                        notes='bulk entry',
                    )

                _notify_staff_if_at_risk(gb)

        messages.success(request, 'Grades saved successfully.')
        return redirect('staff_bulk_grade_entry', course_id=course.pk)

    # ── GET: build grid data ─────────────────────────────────────────
    rows = []
    for student in student_list:
        gb = gradebooks[student.pk]

        # Index existing quiz grades by quiz_number
        quiz_map = {qg.quiz_number: qg for qg in gb.quiz_grades.all()}

        # Index existing exam grades
        exam_map = {}
        for eg in gb.section_exam_grades.all():
            if eg.is_final_exam:
                exam_map['final'] = eg
            else:
                exam_map[eg.exam_number] = eg

        quiz_cells = []
        for qnum in BULK_QUIZZES:
            qg = quiz_map.get(qnum)
            quiz_cells.append({
                'number': qnum,
                'score':  qg.score if qg else '',
                'is_nc':  qg.status == 'not_completed' if qg else False,
                'exists': qg is not None,
            })

        exam_cells = []
        for exam_def in BULK_EXAMS:
            enum   = exam_def['number']
            is_fin = exam_def['is_final']
            ekey   = 'final' if is_fin else enum
            eg     = exam_map.get(ekey)
            exam_cells.append({
                'key':    ekey,
                'label':  exam_def['label'],
                'score':  eg.score if eg else '',
                'is_nc':  eg.status == 'not_completed' if eg else False,
                'exists': eg is not None,
            })

        rows.append({
            'student': student,
            'gb':      gb,
            'quiz_cells': quiz_cells,
            'exam_cells': exam_cells,
        })

    return render(request, 'grades/staff_bulk_grade_entry.html', {
        'course':      course,
        'rows':        rows,
        'quiz_numbers': BULK_QUIZZES,
        'exam_defs':   BULK_EXAMS,
    })


@staff_required
def staff_bulk_convert_nc_to_zero(request, course_id):
    """Convert all 'not completed' quiz and exam grades to 0 for the entire course."""
    from django.db import transaction

    course = get_object_or_404(Course, pk=course_id)

    if request.method != 'POST':
        return redirect('staff_bulk_grade_entry', course_id=course.pk)

    quiz_count = 0
    exam_count = 0

    with transaction.atomic():
        enrollments = CourseEnrollment.objects.filter(course=course).select_related('student')
        for enrollment in enrollments:
            student = enrollment.student
            gb = GradeBook.objects.filter(student=student, course=course).first()
            if not gb or gb.is_finalized:
                continue

            nc_quizzes = gb.quiz_grades.filter(status='not_completed')
            for qg in nc_quizzes:
                old_status = qg.status
                qg.status = QuizGrade.Status.COMPLETED
                qg.score  = 0
                qg.save()
                log_grade_change(
                    gb, request.user, 'update', 'QuizGrade', qg.pk,
                    field_name='score',
                    old_value=f'NC ({old_status})', new_value='0 (completed)',
                    notes='NC → 0 bulk conversion',
                )
                quiz_count += 1

            nc_exams = gb.section_exam_grades.filter(status='not_completed')
            for eg in nc_exams:
                old_status = eg.status
                eg.status = SectionExamGrade.Status.COMPLETED
                eg.score  = 0
                eg.save()
                log_grade_change(
                    gb, request.user, 'update', 'SectionExamGrade', eg.pk,
                    field_name='score',
                    old_value=f'NC ({old_status})', new_value='0 (completed)',
                    notes='NC → 0 bulk conversion',
                )
                exam_count += 1

            _notify_staff_if_at_risk(gb)

    total = quiz_count + exam_count
    if total:
        messages.success(
            request,
            f'Converted {total} "Not Completed" grade(s) to 0 '
            f'({quiz_count} quiz, {exam_count} exam).'
        )
    else:
        messages.info(request, 'No "Not Completed" grades found in this course.')

    return redirect('staff_bulk_grade_entry', course_id=course.pk)


@staff_required
def staff_nc_summary(request, course_id):
    """Quick view of all Not-Completed grades per student in a course."""
    course = get_object_or_404(Course, pk=course_id)
    enrollments = (
        CourseEnrollment.objects
        .filter(course=course)
        .select_related('student')
        .order_by('student__last_name', 'student__first_name')
    )

    rows = []
    for enr in enrollments:
        gb = GradeBook.objects.filter(student=enr.student, course=course).first()
        if not gb:
            continue
        nc_quizzes = gb.quiz_grades.filter(status='not_completed').order_by('quiz_number')
        nc_exams   = gb.section_exam_grades.filter(status='not_completed').order_by('is_final_exam', 'exam_number')
        total_nc   = nc_quizzes.count() + nc_exams.count()
        rows.append({
            'student':    enr.student,
            'gb':         gb,
            'nc_quizzes': nc_quizzes,
            'nc_exams':   nc_exams,
            'total_nc':   total_nc,
        })

    # Sort: students with most NC first
    rows.sort(key=lambda r: -r['total_nc'])

    return render(request, 'grades/staff_nc_summary.html', {
        'course': course,
        'rows':   rows,
        'total_nc_all': sum(r['total_nc'] for r in rows),
    })


@staff_required
def staff_grade_report(request, course_id):
    course = get_object_or_404(Course, pk=course_id)
    sort = request.GET.get('sort', 'name')

    enrollments = CourseEnrollment.objects.filter(course=course).select_related('student')
    rows = []
    for enrollment in enrollments:
        student = enrollment.student
        gb = GradeBook.objects.filter(student=student, course=course).first()
        rows.append({'student': student, 'gb': gb})

    if sort == 'grade':
        rows.sort(key=lambda r: (r['gb'].overall_grade if r['gb'] and r['gb'].overall_grade is not None else -1), reverse=True)
    elif sort == 'passing':
        rows.sort(key=lambda r: (r['gb'].is_passing if r['gb'] else False), reverse=True)
    else:
        rows.sort(key=lambda r: (r['student'].last_name, r['student'].first_name))

    passing_count = sum(1 for r in rows if r['gb'] and r['gb'].is_passing)
    graded_count = sum(1 for r in rows if r['gb'] and r['gb'].overall_grade is not None)
    pass_rate = round(passing_count / graded_count * 100, 1) if graded_count else None

    return render(request, 'grades/staff_class_report.html', {
        'course': course, 'rows': rows, 'sort': sort,
        'passing_count': passing_count, 'graded_count': graded_count, 'pass_rate': pass_rate,
    })


@staff_required
def staff_grade_report_csv(request, course_id):
    import csv
    course = get_object_or_404(Course, pk=course_id)
    enrollments = CourseEnrollment.objects.filter(course=course).select_related('student')

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="{course.name}_grades.csv"'
    writer = csv.writer(response)
    writer.writerow([
        'Student', 'Component 1 (30%)', 'Section Exams (40%)', 'Final Exam (30%)',
        'Overall Grade', 'Letter Grade', 'Passing', 'Meets Completion Requirements',
    ])
    for enrollment in enrollments:
        student = enrollment.student
        gb = GradeBook.objects.filter(student=student, course=course).first()
        writer.writerow([
            student.get_full_name(),
            gb.component_1_average if gb else '',
            gb.section_exam_average if gb else '',
            gb.final_exam_score if gb else '',
            gb.overall_grade if gb else '',
            gb.letter_grade if gb else '—',
            'Yes' if gb and gb.is_passing else 'No',
            'Yes' if gb and gb.meets_completion_requirements else 'No',
        ])
    return response


# ── Instructor views (read-only) ─────────────────────────────────────────────

@instructor_required
def instructor_grade_overview(request):
    instructor = request.user
    assignments = InstructorCourseAssignment.objects.filter(instructor=instructor, is_active=True)
    course_ids = assignments.values_list('course_id', flat=True)
    entry_course_ids = set(assignments.filter(can_enter_grades=True).values_list('course_id', flat=True))

    rows = []
    for enrollment in CourseEnrollment.objects.filter(course_id__in=course_ids).select_related('student', 'course').order_by(
        'course__option_number', 'student__last_name'
    ):
        student = enrollment.student
        gb = GradeBook.objects.filter(student=student, course=enrollment.course).first()
        rows.append({
            'student': student, 'course': enrollment.course, 'gradebook': gb,
            'can_enter_grades': enrollment.course_id in entry_course_ids,
        })

    seen = set()
    nc_course_links = []
    for row in rows:
        if row['course'].pk not in seen:
            seen.add(row['course'].pk)
            nc_course_links.append(row['course'])

    return render(request, 'grades/instructor_overview.html', {'rows': rows, 'nc_course_links': nc_course_links})


@instructor_required
def instructor_nc_summary(request, course_id):
    """Instructor: quick NC summary for one of their assigned courses."""
    from instructor.models import InstructorCourseAssignment
    instructor = request.user
    course = get_object_or_404(Course, pk=course_id)

    # Verify this instructor is assigned to the course
    if not InstructorCourseAssignment.objects.filter(
        instructor=instructor, course=course, is_active=True
    ).exists():
        messages.error(request, 'You are not assigned to this course.')
        return redirect('instructor_grade_overview')

    enrollments = (
        CourseEnrollment.objects
        .filter(course=course)
        .select_related('student')
        .order_by('student__last_name', 'student__first_name')
    )

    rows = []
    for enr in enrollments:
        gb = GradeBook.objects.filter(student=enr.student, course=course).first()
        if not gb:
            continue
        nc_quizzes = gb.quiz_grades.filter(status='not_completed').order_by('quiz_number')
        nc_exams   = gb.section_exam_grades.filter(status='not_completed').order_by('is_final_exam', 'exam_number')
        total_nc   = nc_quizzes.count() + nc_exams.count()
        rows.append({
            'student':    enr.student,
            'gb':         gb,
            'nc_quizzes': nc_quizzes,
            'nc_exams':   nc_exams,
            'total_nc':   total_nc,
        })

    rows.sort(key=lambda r: -r['total_nc'])

    return render(request, 'grades/instructor_nc_summary.html', {
        'course': course,
        'rows':   rows,
        'total_nc_all': sum(r['total_nc'] for r in rows),
    })


@instructor_required
def instructor_gradebook_detail(request, student_id):
    instructor = request.user
    student = get_object_or_404(Student, pk=student_id, role=Student.Role.STUDENT)
    gb, course = _get_or_none_gradebook(student)

    # Only allow viewing students in this instructor's assigned courses
    can_enter_grades = False
    if course:
        assignment = InstructorCourseAssignment.objects.filter(
            instructor=instructor, course=course, is_active=True
        ).first()
        if not assignment:
            messages.error(request, 'You are not assigned to this student\'s course.')
            return redirect('instructor_grade_overview')
        can_enter_grades = assignment.can_enter_grades

    return render(request, 'grades/instructor_gradebook_detail.html', {
        'student': student, 'course': course, 'gb': gb, 'can_enter_grades': can_enter_grades,
    })


# ── Student view (read-only, own gradebook) ───────────────────────────────────

@login_required
def student_grades_view(request):
    student = request.user
    gb, course = _get_or_none_gradebook(student)
    return render(request, 'grades/student_grades.html', {
        'course': course, 'gb': gb,
    })


def _build_progress_report(student):
    from students.models import CourseCompletionRecord

    gb, course = _get_or_none_gradebook(student)
    if not gb or not course:
        return None
    enrollment = CourseEnrollment.objects.filter(student=student, course=course).first()
    if not enrollment:
        return None
    completion_record = CourseCompletionRecord.objects.filter(student=student, course=course).first()
    checklist = None
    if completion_record:
        checklist, _ = certificate_requirements_checklist(student, enrollment, gb, completion_record)

    from .progress_pdf import generate_progress_report
    return generate_progress_report(student, enrollment, gb, completion_record, checklist)


@login_required
def progress_report_pdf(request):
    pdf_bytes = _build_progress_report(request.user)
    if pdf_bytes is None:
        messages.error(request, 'You must be enrolled in a course with a gradebook to generate a progress report.')
        return redirect('student_grades')
    from students.pdf_utils import watermark_if_demo
    pdf_bytes = watermark_if_demo(pdf_bytes)
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    safe_name = request.user.get_full_name().replace(' ', '_')
    file_prefix = settings.AGENCY_SHORT_NAME.replace(' ', '')
    response['Content-Disposition'] = f'inline; filename="{file_prefix}_Progress_Report_{safe_name}.pdf"'
    return response


@staff_required
def staff_progress_report_pdf(request, student_id):
    student = get_object_or_404(Student, pk=student_id, role=Student.Role.STUDENT)
    pdf_bytes = _build_progress_report(student)
    if pdf_bytes is None:
        messages.error(request, f'{student.get_full_name()} does not have a gradebook for their current course yet.')
        return redirect('staff_gradebook_detail', student_id=student_id)
    from students.pdf_utils import watermark_if_demo
    pdf_bytes = watermark_if_demo(pdf_bytes)
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    safe_name = student.get_full_name().replace(' ', '_')
    file_prefix = settings.AGENCY_SHORT_NAME.replace(' ', '')
    response['Content-Disposition'] = f'inline; filename="{file_prefix}_Progress_Report_{safe_name}.pdf"'
    return response
