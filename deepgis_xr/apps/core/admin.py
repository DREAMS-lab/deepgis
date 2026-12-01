from django.contrib import admin
from django import forms
from django.utils.html import format_html

from .models import (
    Image, ImageLabel, ImageSourceType, CategoryType, ImageFilter,
    Color, TiledGISLabel, RasterImage, CategoryLabel, Labeler,
    TrainingDataset, TrainingLabel, ModelVersion, ModelEvaluation,
    Mission, MissionWaypoint, Simulation,
)

admin.site.register(Image)
admin.site.register(ImageSourceType)
admin.site.register(CategoryType)
admin.site.register(ImageFilter)
admin.site.register(Color)
admin.site.register(TiledGISLabel)
admin.site.register(RasterImage)

class CategoryLabelInline(admin.TabularInline):
    model = CategoryLabel
    fields = ('category', 'label_shapes')
    readonly_fields = ('category', 'label_shapes')
    extra = 0
    show_change_link = True
    can_delete = False
    ordering = ['category']

class ImageLabelInline(admin.TabularInline):
    model = ImageLabel
    fields = ('image', 'window', 'pub_date')
    readonly_fields = ('image', 'window', 'pub_date')
    extra = 0
    show_change_link = True
    can_delete = False
    ordering = ['pub_date']

@admin.register(Labeler)
class LabelerAdmin(admin.ModelAdmin):
    fieldsets = [
        ('User', {'fields': ['user']}),
        ('Label Stats', {'fields': ['number_labeled']})
    ]
    readonly_fields = ('number_labeled',)
    inlines = [ImageLabelInline]

    def number_labeled(self, obj):
        return ImageLabel.objects.filter(labeler=obj).count()

class ImageLabelAdminForm(forms.ModelForm):
    class Meta:
        fields = "__all__"
        model = ImageLabel

@admin.register(CategoryLabel)
class CategoryLabelAdmin(admin.ModelAdmin):
    list_display = ('get_category', 'get_label_shapes', 'get_parent_label')
    readonly_fields = ('overlay_image',)

    def get_category(self, obj):
        return obj.category.category_name if obj.category else ''
    get_category.short_description = 'Category'

    def get_label_shapes(self, obj):
        return str(obj.label_shapes)[:50] + '...' if obj.label_shapes else ''
    get_label_shapes.short_description = 'Label Shapes'

    def get_parent_label(self, obj):
        return str(obj.parent_label)
    get_parent_label.short_description = 'Parent Label'

    def overlay_image(self, obj):
        return format_html('<img src="/api/v1/category-labels/{}/overlay" alt="Rendered Label">', obj.id)

@admin.register(ImageLabel)
class ImageLabelAdmin(admin.ModelAdmin):
    list_display = ('get_image', 'get_window', 'get_labeler', 'get_time_taken', 'get_pub_date')
    readonly_fields = ('overlay_image',)
    inlines = [CategoryLabelInline]

    def get_image(self, obj):
        return str(obj.image)
    get_image.short_description = 'Image'

    def get_window(self, obj):
        return str(obj.window)
    get_window.short_description = 'Window'

    def get_labeler(self, obj):
        return str(obj.labeler)
    get_labeler.short_description = 'Labeler'

    def get_time_taken(self, obj):
        return obj.time_taken if obj.time_taken else ''
    get_time_taken.short_description = 'Time Taken'

    def get_pub_date(self, obj):
        return obj.pub_date
    get_pub_date.short_description = 'Publication Date'

    def overlay_image(self, obj):
        return format_html('<img src="/api/v1/image-labels/{}/overlay" alt="Rendered Label">', obj.id)


class TrainingLabelInline(admin.TabularInline):
    model = TrainingLabel
    fields = ('image_label', 'source_prediction_id', 'corrections_made', 'created_at')
    readonly_fields = ('created_at',)
    extra = 0
    show_change_link = True
    can_delete = True
    ordering = ['-created_at']


@admin.register(TrainingDataset)
class TrainingDatasetAdmin(admin.ModelAdmin):
    list_display = ('name', 'created_by', 'status', 'num_annotations', 'num_images', 'created_at')
    list_filter = ('status', 'created_at')
    search_fields = ('name', 'description')
    readonly_fields = ('num_annotations', 'num_images', 'created_at', 'updated_at')
    inlines = [TrainingLabelInline]
    
    fieldsets = [
        ('Basic Information', {
            'fields': ('name', 'description', 'created_by', 'status')
        }),
        ('Statistics', {
            'fields': ('num_annotations', 'num_images', 'created_at', 'updated_at'),
            'classes': ('collapse',)
        }),
    ]


@admin.register(TrainingLabel)
class TrainingLabelAdmin(admin.ModelAdmin):
    list_display = ('dataset', 'image_label', 'source_prediction_id', 'created_at')
    list_filter = ('dataset', 'created_at')
    search_fields = ('dataset__name', 'source_prediction_id', 'image_label__image__name')
    readonly_fields = ('created_at',)
    
    fieldsets = [
        ('Relationships', {
            'fields': ('dataset', 'image_label')
        }),
        ('Metadata', {
            'fields': ('source_prediction_id', 'corrections_made', 'created_at')
        }),
    ]


@admin.register(ModelVersion)
class ModelVersionAdmin(admin.ModelAdmin):
    list_display = ('name', 'version', 'status', 'base_model', 'mAP_score', 'trained_by', 'trained_at')
    list_filter = ('status', 'base_model', 'trained_at')
    search_fields = ('name', 'version', 'description')
    readonly_fields = ('trained_at', 'is_deployed')
    
    fieldsets = [
        ('Basic Information', {
            'fields': ('name', 'version', 'description', 'training_dataset', 'base_model')
        }),
        ('Model Files', {
            'fields': ('model_path', 'config_path')
        }),
        ('Training Metrics', {
            'fields': ('training_loss', 'validation_loss', 'mAP_score')
        }),
        ('Status', {
            'fields': ('status', 'trained_by', 'trained_at', 'deployed_at', 'is_deployed')
        }),
    ]


class MissionWaypointInline(admin.TabularInline):
    model = MissionWaypoint
    fields = ('sequence', 'latitude', 'longitude', 'altitude', 'waypoint_type', 'command', 'speed', 'yaw')
    extra = 0
    show_change_link = True
    can_delete = True
    ordering = ['sequence']


@admin.register(Mission)
class MissionAdmin(admin.ModelAdmin):
    list_display = ('name', 'mission_type', 'status', 'vehicle', 'num_waypoints', 'created_by', 'created_at')
    list_filter = ('status', 'mission_type', 'created_at')
    search_fields = ('name', 'description', 'vehicle__name')
    readonly_fields = ('num_waypoints', 'total_distance', 'created_at', 'updated_at', 'uploaded_at', 'started_at', 'completed_at')
    inlines = [MissionWaypointInline]
    
    fieldsets = [
        ('Basic Information', {
            'fields': ('name', 'description', 'mission_type', 'status', 'vehicle')
        }),
        ('Mission Parameters', {
            'fields': ('default_altitude', 'default_speed', 'return_to_home', 'waypoints')
        }),
        ('Statistics', {
            'fields': ('num_waypoints', 'total_distance'),
            'classes': ('collapse',)
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at', 'uploaded_at', 'started_at', 'completed_at'),
            'classes': ('collapse',)
        }),
    ]


@admin.register(MissionWaypoint)
class MissionWaypointAdmin(admin.ModelAdmin):
    list_display = ('mission', 'sequence', 'latitude', 'longitude', 'altitude', 'waypoint_type', 'command')
    list_filter = ('waypoint_type', 'mission__status', 'mission__mission_type')
    search_fields = ('mission__name',)
    readonly_fields = ('created_at',)
    ordering = ['mission', 'sequence']



@admin.register(Simulation)
class SimulationAdmin(admin.ModelAdmin):
    list_display = ('world', 'host_port', 'kind', 'status', 'commands')
    list_filter = ('kind', 'status', 'commands')
    search_fields = ('slug', 'name', 'world', 'container')
    ordering = ('position', 'name')


@admin.register(ModelEvaluation)
class ModelEvaluationAdmin(admin.ModelAdmin):
    list_display = ('model_version', 'benchmark', 'source', 'body', 'reference_found', 'reference_count',
                    'detection_matched', 'detection_count', 'recall', 'precision', 'created_at')
    list_filter = ('benchmark', 'source', 'body', 'model_version')
    readonly_fields = ('created_at',)
