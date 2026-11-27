from django.contrib import admin
from .models import Shift,Exchange
@admin.register(Shift)
class ShiftAdmin(admin.ModelAdmin):
    list_display = ['external_id','resident','starts_at','ends_at','sector']
    list_filter = ['category','resident_group','requires_reconciliation','sector','resident']
    readonly_fields = ['wants_exchange']
@admin.register(Exchange)
class ExchangeAdmin(admin.ModelAdmin):
    list_display = ['proposer','recipient','offered','requested','status','created_at']
    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False

from .models import SharedActivity,RotationActivity,SyncState
@admin.register(SharedActivity)
class SharedActivityAdmin(admin.ModelAdmin):
    list_display=['sector','starts_at','ends_at']
    filter_horizontal=['residents']
admin.site.register(RotationActivity)
admin.site.register(SyncState)

from .models import Allocation
@admin.register(Allocation)
class AllocationAdmin(admin.ModelAdmin):
    list_display=['proposer','recipient','mine','theirs','status']
    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False

from .models import ResidentAccess
@admin.register(ResidentAccess)
class ResidentAccessAdmin(admin.ModelAdmin):
    list_display=['account','resident']
    autocomplete_fields=['account','resident']

from .models import DriveFolder,SheetSource,IncompleteActivity
@admin.register(DriveFolder)
class DriveFolderAdmin(admin.ModelAdmin):
    list_display=['name','folder_id','enabled','last_success','error']
    readonly_fields=['last_success','error']
@admin.register(SheetSource)
class SheetSourceAdmin(admin.ModelAdmin):
    list_display=['name','format','spreadsheet_id','folder','enabled','error']
    readonly_fields=['error','warnings']
    list_filter=['enabled','format','folder']
@admin.register(IncompleteActivity)
class IncompleteActivityAdmin(admin.ModelAdmin):
    list_display=['date','sector','source_cell','raw_time']
    list_filter=['source','date']
    search_fields=['source_cell','sector']

from .models import ExchangeTopic,ForumComment
@admin.register(ExchangeTopic)
class ExchangeTopicAdmin(admin.ModelAdmin):
    list_display=['poster','shift','published_at','closed_at']
    def has_add_permission(self,request): return False
    def has_change_permission(self,request,obj=None): return False
    def has_delete_permission(self,request,obj=None): return False
@admin.register(ForumComment)
class ForumCommentAdmin(admin.ModelAdmin):
    list_display=['author','topic','created_at']
    readonly_fields=['author','topic','text','created_at']
    def has_add_permission(self,request): return False
    def has_change_permission(self,request,obj=None): return False

from .models import BundleExchange,SheetsWritePreview,SheetsSourceCheck,AccessRequest,SupportEvent,SyncHeartbeat

class SupportReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self,request):return False
    def has_change_permission(self,request,obj=None):return False
    def has_delete_permission(self,request,obj=None):return False
    def has_view_permission(self,request,obj=None):return request.user.is_superuser

@admin.register(BundleExchange)
class BundleHistoryAdmin(SupportReadOnlyAdmin):
    list_display=['id','proposer','recipient','status','created_at','resolved_at']
    list_filter=['status']

@admin.register(SheetsWritePreview)
class WriteHistoryAdmin(SupportReadOnlyAdmin):
    list_display=['id','source','state','created_at','completed_at']
    list_filter=['state','source']

@admin.register(SheetsSourceCheck)
class SourceCheckAdmin(SupportReadOnlyAdmin):
    list_display=['preview','status','verified_at','message']
    list_filter=['status']

@admin.register(AccessRequest)
class AccessRequestAdmin(SupportReadOnlyAdmin):
    list_display=['email','account','status','created_at','resolved_at']
    fields=['email','account','status','created_at','resolved_at','reviewed_by']
    list_filter=['status']

@admin.register(SupportEvent)
class SupportEventAdmin(SupportReadOnlyAdmin):
    list_display=['actor','action','object_type','object_id','created_at']
    list_filter=['action']

admin.site.register(SyncHeartbeat,SupportReadOnlyAdmin)
