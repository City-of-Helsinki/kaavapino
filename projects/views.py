from typing import Union

import pytz
import csv
import re
from datetime import datetime, timedelta, date
import logging
from urllib.parse import unquote

from django.contrib.postgres.search import SearchVector
from django.conf import settings
from django.core.exceptions import FieldError
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.utils import timezone
from django_q.tasks import async_task, result as async_result
from django_q.models import OrmQ
from drf_spectacular.utils import (
    extend_schema_view,
    extend_schema,
    inline_serializer,
    OpenApiParameter,
)
from drf_spectacular.types import OpenApiTypes
from private_storage.views import PrivateStorageDetailView
from rest_framework import viewsets, filters, status, pagination
from rest_framework.decorators import action
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ReadOnlyModelViewSet
from rest_framework_extensions.mixins import NestedViewSetMixin

from projects.exporting.document import render_template
from projects.exporting.report import render_report_to_response
from projects.helpers import (
    DOCUMENT_CONTENT_TYPES,
    get_file_type,
    TRUE,
    get_attribute_lock_data,
    get_attribute_data_filtered_response,
)
from projects.importing import AttributeImporter, AttributeUpdater
from projects.models import (
    FieldComment,
    ProjectComment,
    ProjectDeadline,
    LastReadTimestamp,
    Project,
    ProjectCardSectionAttribute,
    ProjectPhase,
    CommonProjectPhase,
    ProjectType,
    ProjectSubtype,
    ProjectAttributeFile,
    DocumentTemplate,
    EmailTemplate,
    Attribute,
    Report,
    Deadline,
    DocumentLinkSection,
    OverviewFilter,
    OverviewFilterAttribute,
    ProjectPriority,
    DateType,
    ExternalReportLink,
    ProjectAttributeState
)
from projects.models.attribute import AttributeLock, FieldSetAttribute, AttributeValueChoice
from projects.models.utils import create_identifier
from projects.permissions.attributes import AttributeLockPermissions
from projects.permissions.comments import CommentPermissions
from projects.permissions.documents import DocumentPermissions
from projects.permissions.media_file_permissions import (
    has_project_attribute_file_permissions,
)
from projects.permissions.projects import ProjectPermissions
from projects.serializers.comment import (
    CommentSerializer,
    FieldCommentSerializer,
    LastReadTimestampSerializer,
)
from projects.serializers.document import DocumentTemplateSerializer
from projects.serializers.project import (
    ProjectSerializer,
    ProjectSnapshotSerializer,
    ProjectListSerializer,
    ProjectListDeadlineSerializer,
    ProjectOverviewSerializer,
    ProjectOnMapOverviewSerializer,
    ProjectSubtypeOverviewSerializer,
    AdminProjectSerializer,
    ProjectPhaseSerializer,
    ProjectFileSerializer,
    ProjectExternalDocumentSectionSerializer,
    OverviewFilterSerializer,
    SimpleProjectSerializer,
    ProjectPrioritySerializer,
    EmailMessageSerializer,
    ProjectAttributeStateSerializer,
)
from projects.serializers.projectschema import (
    SimpleAttributeSerializer,
    AttributeLockSerializer,
    AdminProjectTypeSchemaSerializer,
    CreateProjectTypeSchemaSerializer,
    EditProjectTypeSchemaSerializer,
    BrowseProjectTypeSchemaSerializer,
    AdminOwnerProjectTypeSchemaSerializer,
    CreateOwnerProjectTypeSchemaSerializer,
    EditOwnerProjectTypeSchemaSerializer,
    ProjectCardSchemaSerializer,
)
from projects.serializers.projecttype import (
    ProjectTypeSerializer,
    ProjectSubtypeSerializer,
)
from projects.serializers.report import ReportSerializer
from projects.serializers.deadline import DeadlineSerializer, DeadlineValidDateSerializer, DeadlineValidationSerializer
from projects.serializers.utils import should_display_deadline
from sitecontent.models import ListViewAttributeColumn
from projects.clamav import clamav_client, FileScanException, FileInfectedException
from projects.mail import mail_client, MailException
from PIL import Image

log = logging.getLogger(__name__)


class PrivateDownloadViewSetMixin:
    def get(self, request, *args, **kwargs):
        if self.slug_url_kwarg and self.url_path_postfix:
            self.kwargs[
                self.slug_url_kwarg
            ] = f"{self.url_path_postfix}/{self.kwargs.get(self.slug_url_kwarg)}"

        return super().get(request, *args, **kwargs)

    def serve_file(self, private_file):
        response = super().serve_file(private_file)

        # Add CORS headers to allow downloads from any origin
        response["Access-Control-Expose-Headers"] = "content-disposition"
        response["Access-Control-Allow-Origin"] = "*"
        return response


class ProjectTypeViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ProjectType.objects.all()
    serializer_class = ProjectTypeSerializer


class ProjectPagination(pagination.PageNumberPagination):
    page_size_query_param = "page_size"


@extend_schema_view(
    retrieve=extend_schema(
        responses={
            200: ProjectSerializer,
            401: OpenApiTypes.STR,
            404: OpenApiTypes.STR,
        },
    ),
    create=extend_schema(
        request=ProjectSerializer,
        responses={
            200: ProjectSerializer,
            400: OpenApiTypes.STR,
            401: OpenApiTypes.STR,
        },
    ),
    update=extend_schema(
        request=ProjectSerializer,
        responses={
            200: ProjectSerializer,
            400: OpenApiTypes.STR,
            401: OpenApiTypes.STR,
        },
    ),
    partial_update=extend_schema(
        request=ProjectSerializer,
        responses={
            200: ProjectSerializer,
            400: OpenApiTypes.STR,
            401: OpenApiTypes.STR,
        },
    ),
)
class ProjectViewSet(NestedViewSetMixin, viewsets.ModelViewSet):
    queryset = Project.objects.all().select_related("user", "subtype", "subtype__project_type", "phase")
    permission_classes = [IsAuthenticated, ProjectPermissions]
    filter_backends = (filters.OrderingFilter,)
    pagination_class = ProjectPagination

    try:
        ordering_fields = [
            "name", "pino_number", "created_at", "modified_at",
            "user__first_name", "user__last_name", "user__ad_id",
            "priority__priority", "subtype__name", "subtype__index",
            "phase__common_project_phase__index",
        ] + [
            f"attribute_data__{attribute.identifier}"
            for attribute in Attribute.objects.filter(searchable=True)
        ]
    except Exception:
        ordering_fields = []


    def get_serializer_class(self):
        if self.action == "list":
            return ProjectListSerializer

        if self.request.query_params.get("snapshot"):
            return ProjectSnapshotSerializer

        user = self.request.user

        if user.has_privilege('admin'):
            return AdminProjectSerializer

        return ProjectSerializer

    def get_queryset(self):
        user = self.request.user
        queryset = self.queryset
        if self.request.method in ['PUT', 'PATCH']:
            queryset = queryset \
                .prefetch_related(
                    'deadlines',
                    'deadlines__deadline',
                    'deadlines__project',
                    'deadlines__deadline__condition_attributes',
                    'deadlines__deadline__initial_calculations',
                    'deadlines__deadline__update_calculations',
                    'target_actions'
                )

        status = self.request.query_params.get("status", None)
        includes_users = self.request.query_params.get("includes_users", None)
        department = self.request.query_params.get("department", None)
        search = self.request.query_params.get("search", None)

        if status is not None and status == "own":
            queryset = self._filter_included_users([self.request.user.ad_id, str(self.request.user.uuid)], queryset)
        if includes_users is not None:
            queryset = self._filter_included_users(self._string_filter_to_list(includes_users), queryset)
        if department is not None:
            queryset = self._search(department, queryset)
        if search is not None:
            queryset = self._search(search, queryset)

        queryset = self._filter_private(queryset, user)

        if self.action == "list" and status is not None:
            if status == "active" or status == "own":
                queryset = queryset.exclude(onhold=True).exclude(archived=True)
            elif status == "onhold":
                queryset = queryset.filter(onhold=True)
            elif status == "archived":
                queryset = queryset.filter(archived=True)
        return queryset.distinct()

    def _string_filter_to_list(self, filter_string):
        return [_filter.strip().lower() for _filter in filter_string.split(",")]

    def _filter_included_users(self, users_list, queryset):
        """
        Filter on all user attributes

        Note: Make sure not to validate the queryset
        at any time as that will result in really long
        query time.

        TODO: Support multiple choice fields for
              users. At the time of implementation
              no such fields existed.
        """

        users_list = [i for i in users_list if i is not None]

        user_queryset = self._filter_users(users_list, queryset)
        user_attributes = Attribute.objects.filter(
            value_type__in=[Attribute.TYPE_USER, Attribute.TYPE_PERSONNEL]
        )

        attribute_data_users = self.queryset.none()
        for attribute in user_attributes:
            if attribute.fieldsets.exists():
                parent_attr = attribute.fieldsets.last()
                attribute_filter = {
                    f"attribute_data__{parent_attr.identifier}__contains": [{f"{attribute.identifier}": users_list[0]}]
                }
            else:
                attribute_filter = {
                    f"attribute_data__{attribute.identifier}__in": users_list
                }
            attribute_data_users = attribute_data_users | queryset.filter(
                **attribute_filter
            )

        return attribute_data_users | user_queryset

    def _filter_users(self, users_list, queryset):
        return queryset.filter(Q(user__uuid__in=users_list) | Q(user__ad_id__in=users_list))

    def _search(self, search, queryset):
        def escape_tsquery(term):
            return re.sub(r'([&|!:()*])', r'\\\1', term)

        # Normalize search string
        search = unquote(search).lower().replace(" ", "").replace("-", "").replace("_", "").replace(".", "")

        # Add 'like' condition for partial matching of single lexeme even
        # it prevents bitmap heap scan of gin index. This might be removed
        # if it creates performance issues in the future
        combined_queryset = queryset.filter(Q(vector_column__icontains=search))
        # Django creates plainto_tsquery() whereas we want to use to_tsquery(),
        # so we'll create our own query to allow prefix matching
        terms = [escape_tsquery(t) for t in search.split()]
        tsquery = " & ".join(terms)
        tsquery += ":*"
        combined_queryset |= queryset.extra(where=["vector_column @@ to_tsquery(%s)"], params=[tsquery])
        return combined_queryset

    @staticmethod
    def _filter_private(queryset, user):
        if user.has_privilege("admin"):
            return queryset

        return queryset.exclude(~Q(user=user) & Q(public=False))

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["action"] = self.action
        context["confirmed_fields"] = self.request.data.get('confirmed_fields', [])
        context["timeline_save"] = self.request.query_params.get('timeline_save', False)

        if self.action == "list":
            context["listview_attribute_columns"] = ListViewAttributeColumn.objects.all().select_related("attribute")
        elif self.action == "deadlines":
            context["project_schedule_cache"] = cache.get(
                "serialized_project_schedules", {}
            )

        return context

    MAX_DEADLINE_PROJECT_IDS = 100

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "ids",
                OpenApiTypes.STR,
                required=True,
                description=(
                    "Comma-separated project ids, "
                    f"at most {MAX_DEADLINE_PROJECT_IDS}"
                ),
            ),
        ],
        responses={
            200: {
                "type": "object",
                "description": "Deadline data keyed by project id",
                "additionalProperties": {
                    "type": "object",
                    "properties": {
                        "phase_start_date": {
                            "type": "string",
                            "format": "date",
                            "nullable": True,
                        },
                        "deadlines": {"type": "array", "items": {"type": "object"}},
                    },
                },
            },
            400: OpenApiTypes.STR,
            401: OpenApiTypes.STR,
        },
    )
    @action(
        methods=["get"],
        detail=False,
        permission_classes=[IsAuthenticated],
    )
    def deadlines(self, request):
        """Return deadline data keyed by project id.

        Ids that don't exist or aren't visible to the user are omitted.
        """
        ids_param = request.query_params.get("ids", "")
        try:
            ids = {int(_id) for _id in ids_param.split(",") if _id.strip()}
        except ValueError:
            return Response(
                "ids must be a comma-separated list of integers",
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not ids:
            return Response("ids is required", status=status.HTTP_400_BAD_REQUEST)
        if len(ids) > self.MAX_DEADLINE_PROJECT_IDS:
            return Response(
                f"At most {self.MAX_DEADLINE_PROJECT_IDS} ids allowed",
                status=status.HTTP_400_BAD_REQUEST,
            )

        queryset = self._filter_private(
            Project.objects.filter(pk__in=ids), request.user
        ).prefetch_related(
            "deadlines",
            "deadlines__deadline",
            "deadlines__deadline__attribute",
            "deadlines__deadline__date_type",
            "deadlines__deadline__phase",
            "deadlines__deadline__phase__project_subtype",
            "deadlines__deadline__subtype",
            "deadlines__deadline__distances_to_previous",
            "deadlines__deadline__distances_to_next",
            "deadlines__project",
            "deadlines__project__deadlines",
        )
        context = self.get_serializer_context()
        return Response({
            project.pk: ProjectListDeadlineSerializer(project, context=context).data
            for project in queryset
        })

    @extend_schema(
        responses={
            200: SimpleProjectSerializer,
            400: OpenApiTypes.STR,
            401: OpenApiTypes.STR,
        },
    )
    @action(
        methods=["get"],
        detail=True,
        permission_classes=[IsAuthenticated, ProjectPermissions],
    )
    def simple(self, request, pk):
        return Response(SimpleProjectSerializer(self.get_object()).data)

    @extend_schema(
        responses={
            200: OpenApiTypes.STR,
            400: OpenApiTypes.STR,
            401: OpenApiTypes.STR
        }
    )
    @action(
        methods=["get"],
        detail=True,
        permission_classes=[IsAuthenticated, ProjectPermissions],
    )
    def attribute_data_filtered(self, request, pk):  # Filter returned Attributes by Attribute.api_visibility
        project = self.get_object()
        attributes = {attr.identifier: attr for attr in Attribute.objects.order_by('pk').all()}
        value_choices = {vc.identifier: vc for vc in AttributeValueChoice.objects.all()}
        generated_attributes = Attribute.objects.filter(calculations__isnull=False)
        ignored = FieldSetAttribute.objects.all().values_list('attribute_target', flat=True)
        if not project.attribute_data:
            return Response(status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response(get_attribute_data_filtered_response(attributes, value_choices, generated_attributes, ignored, project))

    @action(
        methods=['get'],
        detail=False,
        permission_classes=[IsAuthenticated],
    )
    def pino_numbers(self, request):
        pino_numbers = Project.objects.filter(public=True).values_list('pino_number', flat=True)
        return Response(pino_numbers)

    @extend_schema(
        request=ProjectFileSerializer,
        responses={
            200: ProjectFileSerializer,
            400: OpenApiTypes.STR,
            401: OpenApiTypes.STR,
        },
    )
    @action(
        methods=["put"],
        detail=True,
        parser_classes=[MultiPartParser],
        permission_classes=[IsAuthenticated, ProjectPermissions],
    )
    def files(self, request, pk=None):
        project = self.get_object()

        # Query dicts are not mutable by default, temporarily change that
        request.data._mutable = True
        request.data["project"] = project.pk
        request.data._mutable = False

        try:
            file = request.data["file"]
            file_bytes = file.file

            # Large files are uploaded as TemporaryUploadedFile and need to be opened from the temporary file path
            if hasattr(file, 'temporary_file_path'):
                file_bytes = open(file.temporary_file_path(), 'rb')

            clamav_client.scan(file.name, file_bytes)

            context = self.get_serializer_context()
            serializer = ProjectFileSerializer(data=request.data, context=context)
            serializer.is_valid(raise_exception=True)
            instance = serializer.save()

            if instance.attribute.value_type == Attribute.TYPE_IMAGE:
                file_path = instance.file.path
                try:
                    with Image.open(file_path) as image:
                        if image.format == "JPEG" and image.mode == "CMYK":
                            log.info(f"Converting CMYK image to RGB: {file_path}")
                            image = image.convert("RGB")
                            image.save(file_path)
                except Exception as exc:
                    log.error(f"Error validating image: {file_path}", exc)

            return Response(serializer.data)
        except FileScanException as fse:
            log.error(f"File '{fse.file_name}' scanning failed")
            return Response(status=status.HTTP_400_BAD_REQUEST)
        except FileInfectedException as fie:
            log.error(f"File '{fie.file_name}' infected, viruses: {fie.viruses}")
            return Response(status=status.HTTP_406_NOT_ACCEPTABLE)

    @extend_schema(
        responses=inline_serializer('ExternalDocuments', fields={'sections': ProjectExternalDocumentSectionSerializer(many=True)}),
    )
    @action(
        methods=["get"],
        detail=True,
        permission_classes=[IsAuthenticated, ProjectPermissions],
    )
    def external_documents(self, request, pk):
        project = self.get_object()
        return Response({"sections": [
            ProjectExternalDocumentSectionSerializer(
                project, context={"section": document_section}
            ).data
            for document_section in DocumentLinkSection.objects.all().prefetch_related(
                "documentlinkfieldset_set", "documentlinkfieldset_set__fieldset_attribute",
                "documentlinkfieldset_set__document_link_attribute"
            )
        ]})

    def _get_valid_filters(self, filters_view):
        try:
            attrs = OverviewFilterAttribute.objects.filter(
                **{filters_view: True},
            ).prefetch_related("overview_filter")
        except FieldError:
            return None

        filters = {}

        for attr in attrs:
            try:
                filters[attr.overview_filter].append(attr)
            except KeyError:
                filters[attr.overview_filter] = [attr]

        return filters

    def _get_query(self, filters, prefix=""):
        if prefix:
            prefix = f"{prefix}__"

        params = self.request.query_params
        query = Q()
        for filter_obj, attrs in filters.items():
            try:
                split_params = params.get(filter_obj.identifier).split(",")
            except AttributeError:
                continue

            def get_query_for_filter(param):
                q = Q()

                for attr in attrs:
                    # Only supports one-fieldset-deep queries for now
                    attr = attr.attribute
                    # Manipulate search parameter
                    if attr.value_type == Attribute.TYPE_BOOLEAN:
                        param_parsed = \
                            False if param in ["false", "False"] else bool(param)
                    elif attr.value_type == Attribute.TYPE_DATE:
                        try:
                            param_parsed = \
                                datetime.strptime(param, "%Y-%m-%d").date()
                        except (TypeError, ValueError):
                            # Custom handling if only year is provided, doesn't support fieldsets
                            if not attr.fieldsets.count():
                                try:
                                    year = int(param)
                                    gte_date = datetime(year=year, month=1, day=1).date()
                                    lt_date = datetime(year=year+1, month=1, day=1).date()
                                    if attr.static_property:
                                        q_gte = Q(**{f"{prefix}{attr.static_property}__gte": gte_date})
                                        q_lt = Q(**{f"{prefix}{attr.static_property}__lt": lt_date})
                                        q |= Q(q_gte & q_lt)
                                    else:
                                        q_gte = Q(**{f"{prefix}attribute_data__{attr.identifier}__gte": gte_date})
                                        q_lt = Q(**{f"{prefix}attribute_data__{attr.identifier}__lt": lt_date})
                                        q |= Q(q_gte & q_lt)

                                except (TypeError, ValueError):
                                    pass

                            continue

                    elif attr.value_type == Attribute.TYPE_INTEGER:
                        try:
                            param_parsed = int(param)
                        except (TypeError, ValueError):
                            continue
                    elif attr.value_type == Attribute.TYPE_CHOICE:
                        choices = {}
                        for choice in attr.value_choices.all():
                            choices[choice.identifier] = [choice.value,choice.identifier]
                        param_parsed = choices.get(param)
                    else:
                        param_parsed = param

                    # Handle search criteria special cases
                    if attr.value_type == Attribute.TYPE_USER:
                        postfix = "__ad_id"
                    else:
                        postfix = ""

                    if type(param_parsed) is not list:
                        param_parsed = [param_parsed]

                    for pp in param_parsed:
                        # Add to query
                        if attr.fieldsets.first():
                            q |= Q(**{
                                f"{prefix}attribute_data__{attr.fieldsets.first().identifier}{postfix}__contains": \
                                    [{attr.identifier: pp}]
                            })
                        elif attr.static_property:
                            q |= Q(**{f"{prefix}{attr.static_property}{postfix}": pp})
                        else:
                            # TODO: __iexact is no longer needed if kaavaprosessin_kokoluokka
                            # ever gets refactored
                            q |= Q(**{f"{prefix}attribute_data__{attr.identifier}{postfix}__iexact": pp})
                return q

            param_queries = Q()


            for param in split_params:
                param_queries |= get_query_for_filter(param)

            query &= param_queries
        return query

    @extend_schema(
        responses=OverviewFilterSerializer(many=True),
    )
    @action(
        methods=["get"],
        detail=False,
        permission_classes=[IsAuthenticated, ProjectPermissions],
        url_path="overview/filters",
        url_name="projects-overview-filters",
    )
    def overview_filters(self, request):
        queryset = OverviewFilter.objects.all().prefetch_related("attributes")
        return Response(OverviewFilterSerializer(queryset, many=True).data)

    def _parse_date_range(
        self, start_date_str, end_date_str, today=datetime.now().date()
    ):
        try:
            start_date = datetime.strptime(start_date_str, "%Y-%m-%d").date()
        except (TypeError, ValueError):
            start_date = datetime(today.year, 1, 1).date()

        try:
            end_date = datetime.strptime(end_date_str, "%Y-%m-%d").date()
        except (TypeError, ValueError):
            end_date = datetime(start_date.year, 12, 31).date()

        # Can't go backwards in time
        if start_date > end_date:
            [start_date, end_date] = [end_date, start_date]

        return (start_date, end_date, end_date.year)

    @extend_schema(
        parameters=[
          OpenApiParameter("start_date", OpenApiTypes.DATE, OpenApiParameter.QUERY),
          OpenApiParameter("end_date", OpenApiTypes.DATE, OpenApiParameter.QUERY),
        ],
    )
    @action(
        methods=["get"],
        detail=False,
        permission_classes=[IsAuthenticated, ProjectPermissions],
        url_path="overview/floor_area",
        url_name="projects-overview-floor-area"
    )
    def overview_floor_area(self, request):
        today = datetime.now().date()
        start_date = self.request.query_params.get("start_date")
        end_date = self.request.query_params.get("end_date")
        projectsize = self.request.query_params.get("subtype_id",[1,2,3,4,5])
        unit = self.request.query_params.get("vastuuyksikko", None)
        unitquery = Q()
        valid_filters = self._get_valid_filters("filters_floor_area")
        deadline_query = self._get_query(valid_filters, "project")
        project_query = self._get_query(valid_filters)

        if isinstance(projectsize, str):
            projectsize_int = [int(x.strip()) for x in projectsize.split(',') if x]
        else:
            projectsize_int = projectsize
        if unit:
            unit = [(x.strip()) for x in unit.split(',') if x]
            unitquery &= Q(project__attribute_data__vastuuyksikko__in=unit)

        start_date, end_date, year = self._parse_date_range(
            start_date,
            end_date,
            today=today,
        )

        if (end_date-start_date).days > 366:
            return Response(
                {"detail": "Date range has to be 366 days or less"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Dates should be Tuesdays
        start_date += timedelta((1-start_date.weekday()) % 7)
        if end_date.weekday != 1:
            end_date += timedelta(((1-end_date.weekday()) % 7) - 7)

        date_range = [
            start_date + timedelta(days=i)
            for i in range(0, (end_date-start_date+timedelta(days=1)).days, 7)
        ]

        forced_dates = DateType.objects.get(identifier="lautakunnan_kokouspäivät").forced_dates.all()
        forced_dates_remove = [d.original_date for d in forced_dates if d.original_date and d.original_date.year == year]
        forced_dates_add = [d.new_date for d in forced_dates if d.new_date and d.new_date.year == year]
        date_range = [d for d in date_range if d not in forced_dates_remove]
        date_range.extend(forced_dates_add)

        #Dates that is shown in overview graph "Projektit ja kerrosalat lautakunnassa".
        suggested_date_attrs = [
            "milloin_kaavaehdotus_lautakunnassa",
            "milloin_kaavaehdotus_lautakunnassa_2",
            "milloin_kaavaehdotus_lautakunnassa_3",
            "milloin_kaavaehdotus_lautakunnassa_4",
            "milloin_tarkistettu_ehdotus_lautakunnassa",
            "milloin_tarkistettu_ehdotus_lautakunnassa_2",
            "milloin_tarkistettu_ehdotus_lautakunnassa_3",
            "milloin_tarkistettu_ehdotus_lautakunnassa_4",
            "milloin_periaatteet_lautakunnassa",
            "milloin_periaatteet_lautakunnassa_2",
            "milloin_periaatteet_lautakunnassa_3",
            "milloin_periaatteet_lautakunnassa_4",
            "milloin_kaavaluonnos_lautakunnassa",
            "milloin_kaavaluonnos_lautakunnassa_2",
            "milloin_kaavaluonnos_lautakunnassa_3",
            "milloin_kaavaluonnos_lautakunnassa_4",
        ]

        #Select all suggested dates in project deadlines.
        #Can have multiple hits for same project(one project can be shown multiple times in the graph at different dates).
        project_deadlines = ProjectDeadline.objects.filter(
                deadline_query,
                unitquery,
                project__subtype_id__in=projectsize_int,
                project__public=True,
                project__onhold=False,
                deadline__attribute__identifier__in=suggested_date_attrs,
                date__gte=start_date,
                date__lte=end_date,
            ).prefetch_related("project", "project__user",
                               "project__subtype", "project__subtype__project_type",
                               "project__phase", "project__phase__common_project_phase").\
            order_by("project__pk")
        projects_by_date = {
            date: [
                dl.project for dl in filter(
                    lambda dl:
                        dl.date == date and should_display_deadline(dl.project, dl.deadline), project_deadlines
                )
            ]
            for date in date_range
        }

        floor_area_attrs = [
            "kerrosalan_lisays_yhteensa_asuminen",
            "kerrosalan_lisays_yhteensa_julkinen",
            "kerrosalan_lisays_yhteensa_muut",
            "kerrosalan_lisays_yhteensa_toimitila",
        ]
        meeting_attrs = [
            "milloin_tarkistettu_ehdotus_lautakunnassa",
            "milloin_tarkistettu_ehdotus_lautakunnassa_2",
            "milloin_tarkistettu_ehdotus_lautakunnassa_3",
            "milloin_tarkistettu_ehdotus_lautakunnassa_4",
        ]

        project_deadlines = ProjectDeadline.objects.filter(
                deadline_query,
                unitquery,
                project__subtype_id__in=projectsize_int,
                project__public=True,
                project__onhold=False,
                deadline__attribute__identifier__in=meeting_attrs,
                date__gte=start_date,
                date__lte=end_date,
            ).prefetch_related("project").order_by("project__pk").distinct("project__pk")
        projects_in_range_by_date = {
            date: [dl.project for dl in filter(lambda dl: dl.date <= date, project_deadlines)]
            for date in date_range
        }
        projects_in_range = projects_in_range_by_date[end_date]

        confirmed_projects_by_date = {
            date: Project.objects.filter(
                project_query, (
                    Q(attribute_data__tarkistettu_ehdotus_hyvaksytty_kylk__lte=date) |
                    Q(attribute_data__hyvaksymispaatos_pvm__lte=date)
                    ),
                    public=True,
                    onhold=False,
                    pk__in=[p.pk for p in projects_in_range],
                ).order_by("pk")
                for date in date_range
            }

        def get_floor_area(date, attr):
            if date < today:
                projects = confirmed_projects_by_date[date]
            else:
                projects = projects_in_range_by_date[date]

            total = 0

            for project in projects:
                total += int(float(project.attribute_data.get(attr, 0)))

            return total

        floor_area_by_date = {
            start_date: {
                attr: get_floor_area(start_date, attr)
                for attr in floor_area_attrs
            }
        }

        floor_area_by_date[start_date]["total"] = \
            sum(floor_area_by_date[start_date].values())

        for date, prev in zip(date_range[1:], date_range[:-1]):
            if date < today:
                new_projects = set(confirmed_projects_by_date[date]) - \
                    set(confirmed_projects_by_date[prev])
            else:
                new_projects = set(projects_in_range_by_date[date]) - \
                    set(projects_in_range_by_date[prev])

            floor_area_by_date[date] = {}

            for attr in floor_area_attrs:
                total = floor_area_by_date[prev][attr]

                for project in new_projects:
                    total += int(float( \
                        project.attribute_data.get(attr, 0)))

                floor_area_by_date[date][attr] = total

            floor_area_by_date[date]["total"] = \
                sum(floor_area_by_date[date].values())

        total_predicted = sum(floor_area_by_date[date_range[-1]].values())

        latest_tuesday = \
            today - timedelta((today.weekday() - 1) % 7)

        try:
            total_to_date = sum(floor_area_by_date[latest_tuesday].values())
        except KeyError:
            if latest_tuesday > end_date:
                total_to_date = total_predicted
            else:
                total_to_date = 0

        return Response({
            "date": today,
            "total_to_date": total_to_date,
            "total_predicted": total_predicted,
            "daily_stats": [
                {
                    "date": str(date),
                    "meetings": len(projects_by_date[date]),
                    "projects": [
                        ProjectOverviewSerializer(project).data
                        for project in projects_by_date[date]
                    ],
                    "floor_area": {
                        "is_prediction": date >= today,
                        **floor_area_by_date[date],
                    },
                }
                for date in date_range
            ]
        })

    @extend_schema(
        parameters=[
          OpenApiParameter("start_date", OpenApiTypes.DATE, OpenApiParameter.QUERY),
          OpenApiParameter("end_date", OpenApiTypes.DATE, OpenApiParameter.QUERY),
        ],
    )
    @action(
        methods=["get"],
        detail=False,
        permission_classes=[IsAuthenticated, ProjectPermissions],
        url_path="overview/by_subtype",
        url_name="projects-overview-by-subtype"
    )
    def overview_by_subtype(self, request):
        valid_filters = self._get_valid_filters("filters_by_subtype")
        start_date = self.request.query_params.get("start_date")
        end_date = self.request.query_params.get("end_date")
        query = self._get_query(valid_filters)
        queryset = ProjectSubtype.objects.all().prefetch_related("phases")

        # TODO hard-coded for now; consider a new field for Attribute
        date_range_attrs = [
            "projektin_kaynnistys_pvm",
            "tarkistettu_ehdotus_hyvaksytty_kylk",
            "milloin_tarkistettu_ehdotus_lautakunnassa",
            "milloin_tarkistettu_ehdotus_lautakunnassa_2",
            "milloin_tarkistettu_ehdotus_lautakunnassa_3",
            "milloin_tarkistettu_ehdotus_lautakunnassa_4",
        ]

        if start_date or end_date:
            start_date, end_date, end_date_year = self._parse_date_range(start_date, end_date)
            start_query = Q()
            end_query = Q()
            for attr in date_range_attrs:
                start_query |= Q(**{f"attribute_data__{attr}__gte": start_date})
                end_query |= Q(**{f"attribute_data__{attr}__lte": end_date})
            query &= start_query & end_query

        return Response({
            "subtypes": ProjectSubtypeOverviewSerializer(
                queryset, many=True, context={"query": query},
            ).data
        })

    @extend_schema(
        responses={
            200: ProjectOnMapOverviewSerializer(many=True),
            400: OpenApiTypes.STR,
            401: OpenApiTypes.STR,
        },
    )
    @action(
        methods=["get"],
        detail=False,
        permission_classes=[IsAuthenticated, ProjectPermissions],
        url_path="overview/on_map",
        url_name="projects-overview-on-map"
    )
    def overview_on_map(self, request):
        valid_filters = self._get_valid_filters("filters_on_map")
        query = self._get_query(valid_filters)
        queryset = Project.objects.filter(query, public=True, onhold=False, archived=False)\
            .prefetch_related("phase", "phase__common_project_phase", "phase__project_subtype",
                              "subtype", "subtype__project_type",
                              "user",
                              )
        return Response({
            "projects": ProjectOnMapOverviewSerializer(
                queryset, many=True, context={"query": query},
            ).data
        })

    @extend_schema(
        responses={
            200: ProjectPrioritySerializer(many=True),
            400: OpenApiTypes.STR,
            401: OpenApiTypes.STR,
        },
    )
    @action(
        methods=["get"],
        detail=False,
        permission_classes=[IsAuthenticated],
        url_path="priorities",
        url_name="project-priorities"
    )
    def priorities(self, request):
        queryset = ProjectPriority.objects.all()
        return Response({
            "priorities": ProjectPrioritySerializer(queryset, many=True).data
        })
    @extend_schema(
        responses={
            200: OpenApiTypes.STR,
            400: OpenApiTypes.STR,
            500: OpenApiTypes.STR
        },
    )
    @action(
        methods=["get"],
        detail=False,
        permission_classes=[IsAuthenticated],
        url_path="attribute_data",
        url_name="project-attribute-data"
    )
    def attribute_data(self, request):
        attribute_identifier = request.query_params.get("attribute_identifier", None)
        try:
            project_name = request.query_params.get("project_name")
            project = Project.objects.get(name=project_name)
            serializer = self.get_serializer_class()(project, context=self.get_serializer_context())
            attribute_data = serializer.get_attribute_data(project=project)

            if attribute_identifier is not None:
                data = {attribute_identifier: attribute_data[attribute_identifier]}
                return Response(data)

            return Response({"attribute_data": attribute_data})
        except Project.DoesNotExist as exc:
            log.error("Project not found")
            return Response("Project not found", status=status.HTTP_400_BAD_REQUEST)
        except KeyError:
            #  attribute_identifier not found in attribute_data
            return Response({attribute_identifier: ""})
        except Exception as exc:
            log.error("Error in projects/attribute_data %s", exc)
            return Response("Error", status.HTTP_500_INTERNAL_SERVER_ERROR)

    @extend_schema(
        responses={
            200: ProjectAttributeStateSerializer(many=True),
        },
    )
    @action(
        methods=["get"],
        detail=True,
        permission_classes=[IsAuthenticated],
    )
    def attribute_states(self, request, pk):
        project = self.get_object()
        return Response(ProjectAttributeStateSerializer(project.attribute_states.all(), many=True).data)

    def update(self, request, *args, **kwargs):
        fake = request.query_params.get('fake', False)
        # Store the original confirmed_fields before calling update
        # should prevent confirmed fields from moving when updating or validating 
        confirmed_fields = request.data.get('confirmed_fields', [])
        original_attribute_data = request.data.get('attribute_data', {})
        locked_group = request.data.get('locked_group', None)

        if not fake:
            # Actual update logic that saves to db
            return super().update(request, *args, **kwargs)

        # Fast path for validation-only (fake) requests
        project = self.get_object()

        # Get preview deadlines (corrected dates)
        try:
            preview = project.get_preview_deadlines(
                original_attribute_data,
                project.subtype,
                confirmed_fields,
                locked_group=locked_group,
            )
        except ValueError as exc:
            return Response({"error": str(exc), "locked_group": locked_group}, status=status.HTTP_400_BAD_REQUEST)

        # Build result from preview values
        result_attribute_data = {}
        if preview:
            for key, value in preview.items():
                # preview dict has Deadline objects as keys
                if hasattr(key, 'attribute') and key.attribute:
                    identifier = key.attribute.identifier
                    if value is not None:
                        # Format date as string
                        if hasattr(value, 'isoformat'):
                            result_attribute_data[identifier] = value.isoformat()
                        else:
                            result_attribute_data[identifier] = value
                # ALSO include non-deadline keys pushed by backend (visibility bools etc.)
                elif isinstance(key, str):
                    result_attribute_data[key] = value

        # For any payload keys not in result, keep original (for booleans etc)
        for key in original_attribute_data:
            if key not in result_attribute_data:
                result_attribute_data[key] = original_attribute_data[key]

        return Response({"attribute_data": result_attribute_data})


class ProjectPhaseViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ProjectPhase.objects.all().prefetch_related("common_project_phase",
                                                           "project_subtype",
                                                           "project_subtype__project_type")
    serializer_class = ProjectPhaseSerializer


class ProjectCardSchemaViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ProjectCardSectionAttribute.objects.all()\
        .select_related("attribute", "section").prefetch_related("attribute__value_choices")\
        .order_by("section__index", "index")
    serializer_class = ProjectCardSchemaSerializer

    def get_queryset(self):
        project_id = self.request.query_params.get('project', None)
        if not project_id:
            return self.queryset
        else:
            try:
                project = Project.objects.get(pk=int(project_id))
            except Project.DoesNotExist:
                raise Http404
            filtered = []
            for item in self.queryset:
                dls = Deadline.objects.filter(attribute=item.attribute)
                if not dls:
                    continue
                if not any(should_display_deadline(project, dl) for dl in dls):
                    filtered.append(item.pk)
            return self.queryset.exclude(pk__in=filtered)
            

class AttributePagination(pagination.PageNumberPagination):
    page_size = 2000


class AttributeViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Attribute.objects.all()
    serializer_class = SimpleAttributeSerializer
    pagination_class = AttributePagination

    @extend_schema(
        responses={
            200: AttributeLockSerializer,
            400: OpenApiTypes.STR,
            500: OpenApiTypes.STR
        },
    )
    @action(
        methods=["post"],
        detail=False,
        permission_classes=[IsAuthenticated],
        url_path="lock",
        url_name="lock"
    )
    def lock(self, request):
        project_name = request.data["project_name"]
        attribute_lock_data = get_attribute_lock_data(request.data["attribute_identifier"])

        project = Project.objects.filter(name=project_name).first()
        attribute = Attribute.objects.filter(
            identifier=attribute_lock_data.get("attribute_identifier")
        ).first() if attribute_lock_data.get("attribute_identifier") else None
        fieldset_attribute = Attribute.objects.filter(
            identifier=attribute_lock_data.get("fieldset_attribute_identifier")
        ).first() if attribute_lock_data.get("fieldset_attribute_identifier") else None

        if not project or (not attribute and not fieldset_attribute):
            return HttpResponse(status=status.HTTP_400_BAD_REQUEST)

        # Delete other existing AttributeLocks for request user
        queryset = AttributeLock.objects.filter(
            project=project,
            user=request.user
        )
        if attribute:
            queryset.exclude(attribute=attribute)
        elif fieldset_attribute:
            queryset.exclude(
                fieldset_attribute=fieldset_attribute,
                fieldset_attribute_index=attribute_lock_data.get("fieldset_attribute_index")
            )
        queryset.delete()

        if attribute:
            attribute_lock = AttributeLock.objects.filter(
                project=project,
                attribute=attribute
            ).first()
        elif fieldset_attribute:
            attribute_lock = AttributeLock.objects.filter(
                project=project,
                fieldset_attribute=fieldset_attribute,
                fieldset_attribute_index=attribute_lock_data.get("fieldset_attribute_index")
            ).first()
        else:  # Should not happen
            log.error("Unknown error, no attribute or fieldset_attribute exists")
            return HttpResponse(status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        if attribute_lock and (timezone.now() - attribute_lock.timestamp).total_seconds() >= 900:  # 15 min
            attribute_lock.delete()
            attribute_lock = None

        if not attribute_lock:
            attribute_lock, created = AttributeLock.objects.get_or_create(
                project=project,
                attribute=attribute,
                fieldset_attribute=fieldset_attribute,
                fieldset_attribute_index=attribute_lock_data.get("fieldset_attribute_index"),
                user=request.user
            )

        if attribute_lock:
            return Response({
                "attribute_lock": AttributeLockSerializer(
                    attribute_lock,
                    context={'request': request, 'attribute_lock_data': attribute_lock_data}
                ).data
            }, status=status.HTTP_200_OK)

        return HttpResponse(status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @extend_schema(
        responses={
            200: OpenApiTypes.STR,
            400: OpenApiTypes.STR,
            500: OpenApiTypes.STR
        },
    )
    @action(
        methods=["post"],
        detail=False,
        permission_classes=[IsAuthenticated, AttributeLockPermissions],
        url_path="unlock",
        url_name="unlock"
    )
    def unlock(self, request):
        try:
            project_name = request.data["project_name"]

            if not project_name:
                return HttpResponse(status=status.HTTP_400_BAD_REQUEST)

            attribute_lock_data = get_attribute_lock_data(request.data["attribute_identifier"])

            if attribute_lock_data.get("attribute_identifier"):
                AttributeLock.objects.filter(
                    project__name=project_name,
                    attribute__identifier=attribute_lock_data.get("attribute_identifier"),
                    user=request.user,
                ).delete()
            else:
                AttributeLock.objects.filter(
                    project__name=project_name,
                    fieldset_attribute__identifier=attribute_lock_data.get("fieldset_attribute_identifier"),
                    fieldset_attribute_index=attribute_lock_data.get("fieldset_attribute_index"),
                    user=request.user,
                ).delete()
        except Exception as exc:
            log.error(exc)
            return HttpResponse(status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return HttpResponse(status=status.HTTP_200_OK)

    @extend_schema(
        responses={
            200: OpenApiTypes.STR,
            400: OpenApiTypes.STR,
            500: OpenApiTypes.STR
        },
    )
    @action(
        methods=["post"],
        detail=False,
        permission_classes=[IsAuthenticated],
        url_path="unlock_all",
        url_name="unlock_all"
    )
    def unlock_all(self, request):
        project_name = request.data["project_name"]

        if not project_name:
            return HttpResponse(status=status.HTTP_400_BAD_REQUEST)

        try:
            AttributeLock.objects.filter(
                project__name=project_name,
                user=request.user,
            ).delete()
        except Exception as exc:
            log.error(exc)
            return HttpResponse(status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return HttpResponse(status=status.HTTP_200_OK)

    @extend_schema(
        responses={
            200: ProjectAttributeStateSerializer,
            400: OpenApiTypes.STR,
            404: OpenApiTypes.STR,
            500: OpenApiTypes.STR,
        }
    )
    @action(
        methods=["post"],
        detail=False,
        permission_classes=[IsAuthenticated],
        url_path="set_state",
        url_name="set_state"
    )
    def set_state(self, request):
        try:
            project_name = request.data.get("project_name")
            attribute_identifier = request.data.get("attribute_identifier")
            attribute_state = request.data.get("attribute_state", "").lower()

            if not project_name:
                return HttpResponse("Request body is missing project_name", status=status.HTTP_400_BAD_REQUEST)

            if not attribute_identifier:
                return HttpResponse("Request body is missing attribute_identifier", status=status.HTTP_400_BAD_REQUEST)

            if not attribute_state or attribute_state not in ['empty', 'in_progress', 'completed']:
                return HttpResponse("Request body is missing or has invalid attribute_state", status=status.HTTP_400_BAD_REQUEST)

            if "." in attribute_identifier and "[" in attribute_identifier and "]" in attribute_identifier:
                fieldset_attribute_identifier = attribute_identifier.split("[")[0]
                fieldset_attribute_index = attribute_identifier.split("[")[1].split("]")[0]
                attribute_identifier = attribute_identifier.split(".")[1]
            else:
                fieldset_attribute_identifier = request.data.get("fieldset_attribute_identifier", None)
                fieldset_attribute_index = request.data.get("fieldset_attribute_index", None)

            project = Project.objects.filter(name=project_name).first() if project_name else None
            fieldset_attribute = Attribute.objects.filter(identifier=fieldset_attribute_identifier).first() if fieldset_attribute_identifier else None
            attribute = Attribute.objects.filter(identifier=attribute_identifier).first() if attribute_identifier else None

            if not project:
                return HttpResponse("Project not found", status=status.HTTP_404_NOT_FOUND)

            if not attribute:
                return HttpResponse("Attribute not found", status=status.HTTP_404_NOT_FOUND)

            if fieldset_attribute:
                if not fieldset_attribute_index:
                    return HttpResponse("Fieldset attribute index is required when fieldset is given", status=status.HTTP_400_BAD_REQUEST)
                try:
                    FieldSetAttribute.objects.get(attribute_source=fieldset_attribute, attribute_target=attribute)
                except FieldSetAttribute.DoesNotExist:
                    return HttpResponse("Attribute does not belong to the given fieldset", status=status.HTTP_400_BAD_REQUEST)
            elif FieldSetAttribute.objects.filter(attribute_target=attribute).exists():
                return HttpResponse("Attribute belongs to a fieldset but no fieldset_attribute_identifier was provided", status=status.HTTP_400_BAD_REQUEST)

            project_attribute_state, _created = ProjectAttributeState.objects.update_or_create(
                project=project,
                attribute=attribute,
                fieldset_attribute=fieldset_attribute,
                fieldset_attribute_index=fieldset_attribute_index if fieldset_attribute else None,
                defaults={"state": attribute_state}
            )

            return Response(ProjectAttributeStateSerializer(project_attribute_state).data)

        except Exception as exc:
            log.error(exc)
            return HttpResponse("Internal server error", status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@extend_schema(
    parameters=[
      OpenApiParameter("owner", OpenApiTypes.BOOL, OpenApiParameter.QUERY),
      OpenApiParameter("project", OpenApiTypes.INT, OpenApiParameter.QUERY),
    ],
)
class ProjectTypeSchemaViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ProjectType.objects.all()

    def get_serializer_class(self):
        user = self.request.user

        owner = self.request.query_params.get("owner")
        project = self.request.query_params.get("project")

        try:
            project = Project.objects.get(pk=int(project))
        except Exception:
            project = None

        is_owner = \
            owner in ["1", "true", "True"] or \
            project and project.user == user

        if is_owner:
            return {
                "admin": AdminOwnerProjectTypeSchemaSerializer,
                "create": CreateOwnerProjectTypeSchemaSerializer,
                "edit": EditOwnerProjectTypeSchemaSerializer,
            }[user.privilege]
        else:
            return {
                "admin": AdminProjectTypeSchemaSerializer,
                "create": CreateProjectTypeSchemaSerializer,
                "edit": EditProjectTypeSchemaSerializer,
                "browse": BrowseProjectTypeSchemaSerializer,
            }[user.privilege]


class ProjectSubtypeViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ProjectSubtype.objects.all()
    serializer_class = ProjectSubtypeSerializer


class ProjectAttributeFileDownloadView(
    PrivateDownloadViewSetMixin, PrivateStorageDetailView
):
    model = ProjectAttributeFile
    slug_field = "file"
    slug_url_kwarg = "path"
    url_path_postfix = "projects"

    def get_queryset(self):
        # Queryset that is allowed to be downloaded
        return ProjectAttributeFile.objects.all()

    def can_access_file(self, private_file):
        # NOTE: This overrides PRIVATE_STORAGE_AUTH_FUNCTION
        # TODO: Change permission function when user permissions has been implemented
        return has_project_attribute_file_permissions(private_file, self.request)


class FieldCommentViewSet(NestedViewSetMixin, viewsets.ModelViewSet):
    queryset = FieldComment.objects.all().select_related("user").prefetch_related("fieldset_path_locations")
    serializer_class = FieldCommentSerializer
    permission_classes = [IsAuthenticated, CommentPermissions]
    filter_backends = (filters.OrderingFilter,)
    ordering_fields = ("created_at", "modified_at")

    def initial(self, request, *args, **kwargs):
        super(FieldCommentViewSet, self).initial(request, *args, **kwargs)
        self.parent_instance = self.get_parent_instance()

    def get_parent_instance(self):
        qd = self.get_parents_query_dict()
        project_id = qd.get("project")
        project = Project.objects.filter(pk=project_id).first()

        if not project:
            raise Http404
        return project

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["parent_instance"] = self.get_parent_instance()
        return context

    @action(methods=["get"], detail=False, url_path=r"field/(?P<field_identifier>\w+)", url_name="project-field-comments")
    def field_comments(self, request, *args, **kwargs):
        identifier = kwargs.get("field_identifier", "")
        comments = FieldComment.objects \
            .filter(field__identifier=identifier) \
            .select_related("user")
        page = self.paginate_queryset(comments)

        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(comments, many=True)
        return Response(serializer.data)


class CommentViewSet(NestedViewSetMixin, viewsets.ModelViewSet):
    queryset = ProjectComment.objects.all().select_related("user")
    serializer_class = CommentSerializer
    permission_classes = [IsAuthenticated, CommentPermissions]
    filter_backends = (filters.OrderingFilter,)
    ordering_fields = ("created_at", "modified_at")

    def initial(self, request, *args, **kwargs):
        super(CommentViewSet, self).initial(request, *args, **kwargs)
        self.parent_instance = self.get_parent_instance()

    def get_parent_instance(self):
        qd = self.get_parents_query_dict()
        project_id = qd.get("project")
        project = Project.objects.filter(pk=project_id).first()

        if not project:
            raise Http404
        return project

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["parent_instance"] = self.parent_instance
        return context

    @action(methods=["get"], detail=False)
    def unread(self, request, *args, **kwargs):
        try:
            timestamp = LastReadTimestamp.objects.get(
                project=self.parent_instance, user=request.user
            ).timestamp
        except LastReadTimestamp.DoesNotExist:
            timestamp = datetime.now(pytz.utc)

        unread = ProjectComment.objects \
            .filter(created_at__gt=timestamp, project=self.parent_instance) \
            .select_related("user")
        page = self.paginate_queryset(unread)

        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(unread, many=True)
        return Response(serializer.data)

    @action(methods=["post"], detail=False)
    def mark_as_read(self, request, *args, **kwargs):
        serializer = LastReadTimestampSerializer(data=request.data, many=False)
        if serializer.is_valid():
            timestamp, _ = LastReadTimestamp.objects.update_or_create(
                project=self.parent_instance,
                user=request.user,
                defaults={"timestamp": serializer.data["timestamp"]}
            )
            return Response(serializer.data)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class DocumentViewSet(ReadOnlyModelViewSet):
    queryset = DocumentTemplate.objects.all()
    permission_classes = [IsAuthenticated, DocumentPermissions]
    lookup_field = "slug"
    serializer_class = DocumentTemplateSerializer

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.project = self.get_project()

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["project"] = self.project
        return context

    def get_queryset(self):
        phases = CommonProjectPhase.objects.filter(
            phases__project_subtype=self.project.subtype,
        )
        return DocumentTemplate.objects.filter(
            common_project_phases__in=phases,
        ).distinct()

    def get_project(self):
        project_id = self.kwargs.get("project_pk")
        project = Project.objects.filter(pk=project_id).first()

        if not project:
            raise Http404
        return project

    def _set_response_headers(self, response, filename, document_type):
        if filename and document_type:
            response["Content-Disposition"] = "attachment; filename={}.{}".format(
                filename, document_type
            )
        # Since we are not using DRFs response here, we set a custom CORS control header
        response["Access-Control-Expose-Headers"] = "content-disposition"
        response["Access-Control-Allow-Origin"] = "*"

    @extend_schema(
        parameters=[
          OpenApiParameter("task", OpenApiTypes.STR, OpenApiParameter.QUERY),
          OpenApiParameter("filename", OpenApiTypes.STR, OpenApiParameter.QUERY),
          OpenApiParameter("preview", OpenApiTypes.BOOL, OpenApiParameter.QUERY),
        ],
    )
    def retrieve(self, request, *args, **kwargs):
        task_id = request.query_params.get("task")
        filename = request.query_params.get("filename")
        result_type = request.query_params.get("result_type", None)
        document_template = self.get_object()

        if filename is None:
            filename = "{}-{}-{}".format(
                create_identifier(self.project.name),
                document_template.name,
                timezone.now().date(),
            )

        doc_type = result_type or get_file_type(document_template.file.path)

        preview = \
            True if request.query_params.get("preview") in TRUE \
                else False

        immediate = \
            True if request.query_params.get("immediate") in TRUE \
                else False

        if immediate:
            document = render_template(self.project, document_template, preview, result_type)
            if document and document != "error":
                response = HttpResponse(
                    document,
                    content_type=DOCUMENT_CONTENT_TYPES[doc_type],
                )
                self._set_response_headers(response, filename, doc_type)
            else:
                response = HttpResponse(status=status.HTTP_500_INTERNAL_SERVER_ERROR)
                self._set_response_headers(response, None, None)
            return response

        if task_id:
            result = async_result(task_id)
            if result:
                if result != "error":
                    response = HttpResponse(
                        result,
                        content_type=DOCUMENT_CONTENT_TYPES[doc_type],
                    )
                    self._set_response_headers(response, filename, doc_type)
                else:
                    response = HttpResponse(status=status.HTTP_500_INTERNAL_SERVER_ERROR)
                    self._set_response_headers(response, None, None)
                return response

            queued_ids = [
                ormq.task_id() for ormq in OrmQ.objects.all()
            ]
            if task_id in queued_ids:
                return Response(
                    {"detail": task_id},
                    status=status.HTTP_202_ACCEPTED,
                )
            else:
                return Response(
                    {"detail": "Requested task not found"},
                    status=status.HTTP_404_NOT_FOUND,
                )

        document_task = async_task(
            render_template,
            self.project, document_template, preview, result_type,
        )

        return Response(
            {"detail": document_task},
            status=status.HTTP_202_ACCEPTED,
        )

    @extend_schema(
        responses={
            200: DocumentTemplateSerializer(many=True),
            400: OpenApiTypes.STR,
            401: OpenApiTypes.STR,
        },
    )
    def list(self, request, *args, **kwargs):
        qs = self.get_queryset().filter(project_card_default_template=False)
        return Response(
            self.get_serializer(qs, many=True).data,
            status=status.HTTP_200_OK
        )


class DocumentTemplateDownloadView(
    PrivateDownloadViewSetMixin, PrivateStorageDetailView
):
    model = DocumentTemplate
    slug_field = "file"
    slug_url_kwarg = "path"
    url_path_postfix = "document_templates"

    def get_queryset(self):
        # Queryset that is allowed to be downloaded
        return self.model.objects.all()

    def can_access_file(self, private_file):
        return self.request.user.has_privilege("admin")


class EmailViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = EmailTemplate.objects.none()
    permission_classes = [IsAuthenticated]
    serializer_class = EmailMessageSerializer

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="subject",
                type=str,
                description="Subject of the email message",
                required=True
            ),
            OpenApiParameter(
                name="recipient",
                type=Union[str, int],
                description="Recipient of the email message (Either user id or email address)",
                required=True
            ),
            OpenApiParameter(
                name="message",
                type=str,
                description="Message to be sent (Optional if using template and context)",
                required=False
            ),
            OpenApiParameter(
                name="scheduled_time",
                type=str,
                description="Scheduled time to send the message at",
                required=False,
            ),
            OpenApiParameter(
                name="template_id",
                type=str,
                description="Id of the template to use. Templates can be edited in Django admin",
                required=False,
            ),
            OpenApiParameter(
                name="context",
                type=dict,
                description="Context to use with the template (List of key-value pairs matching template fields)",
            ),
        ],
        responses={
            200: OpenApiTypes.STR,
            400: OpenApiTypes.STR,
            500: OpenApiTypes.STR
        },
    )
    @action(
        methods=["post"],
        detail=False,
        permission_classes=[IsAuthenticated],
        url_path="send_email",
        url_name="send_email"
    )
    def send_email(self, request):
        serializer = EmailMessageSerializer(data=request.data)
        if serializer.is_valid():
            # All validation passed, data is clean
            validated_data = serializer.validated_data

            try:
                if validated_data.get('scheduled_time'):
                    # Save scheduled EmailMessage to be sent later
                    serializer.save()
                    return Response("Email scheduled successfully", status=status.HTTP_200_OK)
                else:
                    # Send immediately
                    template = validated_data.get('template')
                    if template:
                        mail_client.send_template_to_email(
                            validated_data['recipient'],
                            validated_data['subject'],
                            validated_data['message'],
                            template,
                            validated_data.get('context')
                        )
                    else:
                        mail_client.send_mail_to_email(
                            validated_data['recipient'],
                            validated_data['subject'],
                            validated_data['message']
                        )
                    return Response("Email sent", status=status.HTTP_200_OK)
            except MailException as exc:
                log.error("Error in send_mail, %s", exc)
                return Response("Error", status=status.HTTP_500_INTERNAL_SERVER_ERROR)
            except Exception as exc:
                log.error("Error in send_mail, %s", exc)
                return Response("Error", status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        else:
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class EmailTemplateDownloadView(
    PrivateDownloadViewSetMixin, PrivateStorageDetailView
):
    model = EmailTemplate
    slug_field = "file"
    slug_url_kwarg = "path"
    url_path_postfix = "email_templates"

    def get_queryset(self):
        # Queryset that is allowed to be downloaded
        return self.model.objects.all()

    def can_access_file(self, private_file):
        return self.request.user.has_privilege("admin")

@action(
    methods=["post"],
    detail=True,
    permission_classes=[IsAuthenticated, ProjectPermissions],
)
class UploadSpecifications(APIView):
    parser_classes = (MultiPartParser,)
    permission_classes = [IsAuthenticated, IsAdminUser]

    def post(self, request, format=None):
        if request.FILES and request.FILES["specifications"]:
            specifications_file = request.FILES["specifications"]

            options = {"filename": specifications_file}
            attribute_importer = AttributeImporter(options)
            attribute_importer.run()

        return redirect(".")


@action(
    methods=["post"],
    detail=True,
    permission_classes=[IsAuthenticated, ProjectPermissions],
)
class UploadAttributeUpdate(APIView):
    parser_classes = (MultiPartParser,)
    permission_classes = [IsAuthenticated, IsAdminUser]

    def post(self, request, format=None):
        if request.FILES and request.FILES["specifications"]:
            specifications_file = request.FILES["specifications"]

            options = {"filename": specifications_file}
            attribute_importer = AttributeUpdater(options)
            attribute_importer.run()

        return redirect(".")


def admin_attribute_updater_template(request):
    response = HttpResponse(
        content_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="muuttuneet-tunnisteet-template.csv"'},
    )

    writer = csv.writer(response)
    writer.writerow(["Korvattava tunniste", "Korvaava tunniste"])
    writer.writerow(["vanha_tunniste", "uusi_tunniste"])

    return response


class ReportViewSet(ReadOnlyModelViewSet):
    queryset = Report.objects.filter(hidden=False)
    serializer_class = ReportSerializer

    def get_queryset(self):
        user = self.request.user
        queryset = self.queryset

        if not user.has_privilege('admin'):
            queryset = queryset.exclude(is_admin_report=True)

        return queryset

    def get_project_queryset(self, report):
        params = self.request.query_params
        filters = report.filters.filter(
            identifier__in=params.keys()
        )
        if report.name == "Tietopyyntö":
            return self._get_tietopyynto_project_queryset(filters, params)
        elif report.name == "Keskeytyneet projektit":
            projects = Project.objects.filter(onhold=True, public=True)
            for report_filter in filters:
                projects = report_filter.filter_projects(
                    params.get(report_filter.identifier),
                    queryset=projects,
                )
            return projects
        else:
            projects = Project.objects.filter(onhold=False, public=True)
            for report_filter in filters:
                projects = report_filter.filter_projects(
                    params.get(report_filter.identifier),
                    queryset=projects,
                )
        return projects

    def _get_tietopyynto_project_queryset(self, filters, params):
        projects = None
        report_filters = {f.identifier: params.get(f.identifier) for f in filters}
        for report_filter in filters:
            projects = report_filter.filter_tietopyynto_data_request(
                report_filters,
                queryset=projects if projects is not None else Project.objects.all(),
            )
            break  # We are simultaneously filtering with both identifiers (etunimi, sukunimi) so skip further loops

        return projects if projects is not None else Project.objects.all()

    def retrieve(self, request, *args, **kwargs):
        task_id = request.query_params.get("task")

        if task_id:
            result = async_result(task_id)
            if result:
                return result

            queued_ids = [
                ormq.task_id() for ormq in OrmQ.objects.all()
            ]
            if task_id in queued_ids:
                return Response(
                    {"detail": task_id},
                    status=status.HTTP_202_ACCEPTED,
                )
            else:
                return Response(
                    {"detail": "Requested task not found"},
                    status=status.HTTP_404_NOT_FOUND,
                )

        filename = request.query_params.get("filename")
        report = self.get_object()
        preview = self.request.query_params.get("preview", None) in [
            "True", "true", "1",
        ]
        try:
            limit = int(self.request.query_params.get("limit", None))
        except (ValueError, TypeError):
            limit = None

        project_ids = [
            project.pk for project in self.get_project_queryset(report)
        ]

        if filename is None:
            filename = "{}-{}".format(
                create_identifier(report.name), timezone.now().date()
            )

        if not preview:
            response = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            response["Access-Control-Expose-Headers"] = "content-disposition"
            response["Content-Disposition"] = "attachment; filename={}.xlsx".format(filename)
        else:
            response = HttpResponse(content_type="text/csv; header=present; charset=UTF-8")

        # Since we are not using DRFs response here, we set a custom CORS control header
        response["Access-Control-Allow-Origin"] = "*"

        report_task = async_task(
            render_report_to_response,
            report, project_ids, response, preview, limit,
        )

        return Response(
            {"detail": report_task},
            status=status.HTTP_202_ACCEPTED,
        )

    @extend_schema(
        responses={
            200: ReportSerializer,
            400: OpenApiTypes.STR,
            401: OpenApiTypes.STR,
        },
    )
    def list(self, request, *args, **kwargs):
        self.serializer_class = ReportSerializer
        return super().list(request, *args, **kwargs)

    @extend_schema(
        responses={200: OpenApiTypes.OBJECT},
    )
    @action(
        methods=["get"],
        detail=False,
        url_path="external_link",
        url_name="external_link",
    )
    def external_link(self, request):
        link = ExternalReportLink.objects.first()
        return Response({"url": link.url if link else None})


class DeadlineSchemaViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = DeadlineSerializer
    queryset = Deadline.objects.all()

    def get_queryset(self):
        try:
            subtype = int(self.request.query_params.get("subtype", None))
        except (ValueError, TypeError):
            subtype = None

        filters = {}

        if subtype:
            filters["phase__project_subtype__id"] = subtype

        return Deadline.objects.filter(**filters)

    @extend_schema(
        responses={
            200: DeadlineValidDateSerializer,
            500: OpenApiTypes.STR
        },
    )
    @action(
        methods=["get"],
        detail=False,
        permission_classes=[],
        url_path="date_types",
        url_name="date_types"
    )
    def date_types(self, request):
        serialized_date_types = cache.get("serialized_date_types", {})
        if not serialized_date_types:
            current_year = datetime.now().year
            for date_type in DateType.objects.all():
                serialized_date_types[date_type.identifier] = \
                    {
                        "identifier": date_type.identifier,
                        "name": date_type.name,
                        "dates": date_type.get_dates_between(current_year - 20, current_year + 20)
                    }
            dates = []
            current_date = date(date.today().year - 20, 1, 1)
            end_date = date(date.today().year + 20, 12, 31)

            while current_date < end_date:
                dates.append(current_date)
                current_date += timedelta(days=1)

            workdays = serialized_date_types["arkipäivät"]["dates"]
            disabled_dates = [d for d in dates if d not in workdays]
            serialized_date_types["disabled_dates"] = {
                "identifier": "disabled_dates",
                "name": "Disabled dates",
                "dates": disabled_dates
            }

            cache.set("serialized_date_types", serialized_date_types, 60 * 60 * 24)
        return Response(
            DeadlineValidDateSerializer(
                {"date_types": serialized_date_types}
            ).data, status=status.HTTP_200_OK
        )

    @extend_schema(
        responses={
            200: DeadlineValidationSerializer,
            400: OpenApiTypes.STR,
            500: OpenApiTypes.STR
        },
    )
    @action(
        methods=["get"],
        detail=False,
        permission_classes=[IsAuthenticated],
        url_path="validate",
        url_name="validate"
    )
    def validate(self, request):
        identifier = request.query_params.get("identifier", None)
        project_name = request.query_params.get("project", None)
        date_str = request.query_params.get("date", None)

        if not identifier or not project_name or not date_str:
            return HttpResponse("Error, missing parameters", status=status.HTTP_400_BAD_REQUEST)

        def get_serializer_data(error_reason=None, suggested_date=None, conflicting_deadline=None):
            return {
                "identifier": identifier,
                "project": project_name,
                "date": date_str,
                "error_reason": error_reason,
                "suggested_date": suggested_date if error_reason else None,
                "conflicting_deadline": conflicting_deadline.deadline.attribute.identifier if conflicting_deadline and conflicting_deadline.deadline.attribute else None,
                "conflicting_deadline_abbreviation": conflicting_deadline.deadline.abbreviation if conflicting_deadline else None
            }

        try:
            attribute = Attribute.objects.get(identifier=identifier)
            project = Project.objects.get(name=project_name)
            date = datetime.strptime(date_str, "%Y-%m-%d").date()

            def validate_date(date, initial_error_reason=None):
                for attr_dl in attribute.deadline.filter(subtype=project.subtype):
                    try:
                        assert attr_dl.date_type.is_valid_date(date)
                    except AttributeError:
                        pass
                    except AssertionError:
                        valid_date = attr_dl.date_type.get_closest_valid_date(date)
                        return validate_date(valid_date, initial_error_reason="invalid_date")
                    for distance in attr_dl.distances_to_previous.all():
                        # Skip this distance rule if its conditions are not met
                        if not distance.check_conditions(project.attribute_data):
                            continue
                        try:
                            prev_dl = project.deadlines.get(deadline=distance.previous_deadline)
                            if distance.date_type:
                                first_valid_day = distance.date_type.valid_days_from(
                                    prev_dl.date,
                                    distance.distance_from_previous
                                )
                                valid_date = attr_dl.date_type.get_closest_valid_date(first_valid_day) if attr_dl.date_type else first_valid_day
                                if valid_date > date:
                                    return Response(
                                        DeadlineValidationSerializer(get_serializer_data("invalid_distance_to_previous", valid_date, prev_dl)).data,
                                        status=status.HTTP_200_OK
                                    )
                            elif prev_dl.date + timedelta(days=distance.distance_from_previous) > date:
                                valid_date = prev_dl.date + timedelta(days=distance.distance_from_previous)
                                return Response(
                                    DeadlineValidationSerializer(get_serializer_data("invalid_distance_to_previous", valid_date, prev_dl)).data,
                                    status=status.HTTP_200_OK
                                )
                        except ProjectDeadline.DoesNotExist:
                            pass

                    for distance in attr_dl.distances_to_next.all():
                        # Skip this distance rule if its conditions are not met
                        if not distance.check_conditions(project.attribute_data):
                            continue
                        try:
                            next_dl = project.deadlines.get(deadline=distance.deadline)
                            if distance.date_type:
                                first_valid_day = distance.date_type.valid_days_from(
                                    next_dl.date,
                                    -distance.distance_from_previous
                                )
                                valid_date = attr_dl.date_type.get_closest_valid_date(first_valid_day) if attr_dl.date_type else first_valid_day
                                if valid_date < date:
                                    return Response(
                                        DeadlineValidationSerializer(get_serializer_data("invalid_distance_to_next", valid_date, next_dl)).data,
                                        status=status.HTTP_200_OK
                                    )
                            elif next_dl.date - timedelta(days=distance.distance_from_previous) < date:
                                valid_date = next_dl.date - timedelta(days=distance.distance_from_previous)
                                return Response(
                                    DeadlineValidationSerializer(get_serializer_data("invalid_distance_to_next", valid_date, next_dl)).data,
                                    status=status.HTTP_200_OK
                                )
                        except ProjectDeadline.DoesNotExist:
                            pass

                return Response(DeadlineValidationSerializer(get_serializer_data(initial_error_reason, date)).data, status=status.HTTP_200_OK)

            return validate_date(date)
        except Exception as exc:
            log.error("Error", exc)
            return HttpResponse("Error", status=status.HTTP_500_INTERNAL_SERVER_ERROR)

